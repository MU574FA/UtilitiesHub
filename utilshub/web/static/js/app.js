// UtilsHub Web SPA Bootstrap, Shell Navigation, SSE Integration, Shortcuts & Tool Router.

import { el, apiGet, apiPost } from './api.js';
import { store, subscribe, applyBootstrap, applyToolsSnapshot, findToolMeta } from './state.js';
import { applyPalette } from './theme.js';
import { confirmDialog, showContextMenu, closeDetailDrawer, toast } from './modal.js';
import { startEvents } from './sse.js';
import { openCommandPalette } from './components/command_palette.js';
import { renderHubBar } from './components/hub_bar.js';
import { createPageViewer } from './components/viewer.js';
import { mountHome } from './tools/home.js';
import { mountVisaTracker } from './tools/visa.js';
import { mountCvSorter } from './tools/cv_sorter.js';
import { mountDocPacker } from './tools/docpacker.js';
import { mountCandidateLookup } from './tools/candidate_lookup.js';
import { mountFilePicker } from './tools/file_picker.js';
import { mountCleanup } from './tools/cleanup.js';
import { mountPdfDesk } from './tools/pdf_desk.js';
import { mountExtractHub } from './tools/extract.js';
import { mountMatchHub } from './tools/match.js';
import { mountAutomationHub } from './tools/automation.js';
import { mountSettings } from './views/settings.js';

let activeHandle = null;
let dragNavId = null;

function applyShellPrefs() {
  const shell = document.getElementById('app');
  const s = store.settingsSummary || {};
  const navStyle = s['window.nav_style'] === 'tabs' ? 'tabs' : 'sidebar';
  const compact = Boolean(s['window.sidebar_compact']);
  const showStatus = s['window.show_statusbar'] !== false;

  shell.setAttribute('data-nav', navStyle);
  shell.classList.toggle('compact-rail', compact);

  const topTabs = document.getElementById('top-tabs-bar');
  topTabs.classList.toggle('hidden', navStyle !== 'tabs');

  const statusBar = document.getElementById('status-bar');
  statusBar.classList.toggle('hidden', !showStatus);
}

function renderNavigation() {
  const rail = document.getElementById('nav-rail');
  const topTabs = document.getElementById('top-tabs-bar');
  const visible = (store.tools || []).filter((t) => !t.hidden);

  rail.innerHTML = '';
  rail.appendChild(el('div', { class: 'rail-brand' }, [
    el('span', { class: 'rail-brand-logo', text: '⚡' }),
    el('span', { class: 'rail-brand-text', text: store.appName || 'Utils Hub' }),
  ]));

  const list = el('div', { class: 'rail-list' });
  topTabs.innerHTML = '';

  for (const t of visible) {
    const isActive = store.viewMode === 'tool' && store.activeTool === t.id;
    const badgeVal = store.badges[t.id] || t.badge || '';

    const navContextMenu = (ev) => {
      ev.preventDefault();
      const items = [
        { label: `Open ${t.title}`, action: () => navigateTo(t.id) },
      ];
      if (t.id !== 'home') {
        items.push({ separator: true });
        items.push({
          label: 'Move up / earlier',
          action: async () => {
            const snap = await apiPost('/api/tools/move', { id: t.id, delta: -1 });
            applyToolsSnapshot(snap);
          },
        });
        items.push({
          label: 'Move down / later',
          action: async () => {
            const snap = await apiPost('/api/tools/move', { id: t.id, delta: 1 });
            applyToolsSnapshot(snap);
          },
        });
        items.push({
          label: 'Hide tool',
          action: async () => {
            const snap = await apiPost('/api/tools/visibility', { id: t.id, hidden: true });
            applyToolsSnapshot(snap);
            if (store.activeTool === t.id) navigateTo('home');
          },
        });
      }
      items.push({ separator: true });
      items.push({ label: 'Customize tools…', action: () => openSettings('home') });
      showContextMenu(ev.clientX, ev.clientY, items);
    };

    const btn = el('button', {
      class: `nav-item ${isActive ? 'active' : ''}`,
      type: 'button',
      title: t.title,
      draggable: t.id !== 'home' ? 'true' : 'false',
      onClick: () => navigateTo(t.id),
      onContextmenu: navContextMenu,
    }, [
      el('span', { class: 'nav-icon', text: t.icon || '🧰' }),
      el('span', { class: 'nav-label', text: t.title }),
      badgeVal ? el('span', { class: 'nav-badge', text: badgeVal }) : null,
    ]);

    if (t.id !== 'home') {
      btn.addEventListener('dragstart', () => { dragNavId = t.id; btn.classList.add('dragging'); });
      btn.addEventListener('dragend', () => { dragNavId = null; btn.classList.remove('dragging'); });
      btn.addEventListener('dragover', (e) => { e.preventDefault(); btn.classList.add('drag-over'); });
      btn.addEventListener('dragleave', () => btn.classList.remove('drag-over'));
      btn.addEventListener('drop', async (e) => {
        e.preventDefault();
        btn.classList.remove('drag-over');
        if (!dragNavId || dragNavId === t.id) return;
        const order = (store.order || []).filter((id) => id !== dragNavId);
        const idx = order.indexOf(t.id);
        order.splice(idx, 0, dragNavId);
        const snap = await apiPost('/api/tools/order', { order });
        applyToolsSnapshot(snap);
      });
    }
    list.appendChild(btn);

    // Top tabs mirror
    topTabs.appendChild(el('button', {
      class: `top-tab-pill ${isActive ? 'active' : ''}`,
      type: 'button',
      onClick: () => navigateTo(t.id),
      onContextmenu: navContextMenu,
    }, [
      el('span', { text: t.icon || '🧰' }),
      el('span', { text: t.title }),
      badgeVal ? el('span', { class: 'badge accent', text: badgeVal }) : null,
    ]));
  }

  rail.appendChild(list);
  rail.appendChild(el('div', { class: 'rail-footer' }, [
    el('button', {
      class: `nav-item ${store.viewMode === 'settings' ? 'active' : ''}`,
      type: 'button',
      title: 'Settings (Ctrl+,)',
      onClick: () => openSettings(store.settingsPage || 'general'),
    }, [
      el('span', { class: 'nav-icon', text: '⚙' }),
      el('span', { class: 'rail-footer-label', text: 'Settings' }),
    ]),
    el('button', {
      class: 'nav-item',
      type: 'button',
      title: 'Switch to Classic UI',
      onClick: triggerSwitchToClassic,
    }, [
      el('span', { class: 'nav-icon', text: '🖥' }),
      el('span', { class: 'rail-footer-label', text: 'Classic UI' }),
    ]),
  ]));
}

function renderJobsAndLogs() {
  const jobs = store.jobs || [];
  const running = jobs.filter((j) => j.status === 'running' || j.status === 'queued');

  const dot = document.getElementById('jobs-dot');
  const pillLbl = document.getElementById('jobs-pill-label');
  const statusJobs = document.getElementById('status-jobs');
  if (dot) dot.className = `jobs-dot ${running.length ? 'running' : ''}`;
  if (pillLbl) pillLbl.textContent = running.length ? `Jobs (${running.length})` : 'Activity';
  if (statusJobs) statusJobs.textContent = running.length ? `${running[0].title} (${Math.round((running[0].fraction || 0) * 100)}%)` : '';

  const jobsList = document.getElementById('jobs-list');
  if (jobsList) {
    jobsList.innerHTML = '';
    if (!jobs.length) {
      jobsList.appendChild(el('div', { class: 'muted', text: 'No background jobs yet.' }));
    } else {
      for (const j of jobs.slice(0, 25)) {
        const pct = Math.round((j.fraction || 0) * 100);
        const active = j.status === 'running' || j.status === 'queued';
        jobsList.appendChild(el('div', { class: 'job-card' }, [
          el('div', { class: 'toolbar' }, [
            el('strong', { style: { fontSize: '12.5px' }, text: j.title }),
            el('div', { class: 'toolbar-spacer' }),
            el('span', { class: `badge ${j.status === 'done' ? 'ok' : (j.status === 'error' ? 'err' : 'info')}`, text: j.status }),
            active
              ? el('button', {
                  class: 'btn btn-xs btn-danger',
                  type: 'button',
                  text: 'Cancel',
                  onClick: () => apiPost(`/api/jobs/${j.id}/cancel`, {}),
                })
              : null,
          ]),
          j.message ? el('div', { class: 'muted', style: { fontSize: '11.5px', marginTop: '3px' }, text: j.message }) : null,
          j.error ? el('div', { class: 'badge err', style: { marginTop: '4px' }, text: j.error }) : null,
          active ? el('div', { class: 'progress-bar' }, el('div', { class: 'progress-fill', style: { width: `${pct}%` } })) : null,
        ]));
      }
    }
  }

  const logList = document.getElementById('activity-log-list');
  if (logList) {
    logList.innerHTML = '';
    for (const l of [...(store.logs || [])].slice(-60).reverse()) {
      logList.appendChild(el('div', { class: `log-row ${l.level || ''}` }, [
        el('span', { class: 'muted', text: l.stamp || '' }),
        l.tool ? el('span', { class: 'badge', text: l.tool }) : null,
        el('span', { text: l.message || '' }),
      ]));
    }
  }
}

async function navigateTo(toolId, tabId = '', selectId = '', extraOpts = {}) {
  closeDetailDrawer();
  const meta = findToolMeta(toolId);
  let targetTop = toolId;
  let targetTab = tabId;
  if (meta && meta.host_id) {
    targetTop = meta.host_id;
    targetTab = meta.id;
  }
  const topMeta = findToolMeta(targetTop) || findToolMeta('home');
  if (!topMeta) return;

  if (topMeta.is_hub) {
    if (!targetTab || !(topMeta.members || []).some((m) => m.id === targetTab)) {
      targetTab = topMeta.last_tab || topMeta.members?.[0]?.id || '';
    }
    try {
      await apiPost(`/api/hubs/${encodeURIComponent(topMeta.id)}/select-tab`, { tab_id: targetTab });
      topMeta.last_tab = targetTab;
    } catch { /* ignore */ }
  } else {
    targetTab = '';
    apiPost('/api/settings/set', { key: 'window.last_tool', value: topMeta.id }).catch(() => {});
  }

  store.viewMode = 'tool';
  store.activeTool = topMeta.id;
  store.activeTab = targetTab;
  store.selectId = selectId;

  const activeDescMeta = (topMeta.is_hub ? (topMeta.members || []).find((m) => m.id === targetTab) : null) || topMeta;
  document.getElementById('active-tool-title').textContent = `${topMeta.icon || ''} ${topMeta.title}`.trim();
  document.getElementById('active-tool-desc').textContent = activeDescMeta.description || '';
  document.getElementById('status-text').textContent = activeDescMeta.title || topMeta.title;

  renderNavigation();

  const hubMount = document.getElementById('hub-bar-mount');
  await renderHubBar(
    hubMount,
    topMeta,
    targetTab,
    (nextTab) => navigateTo(topMeta.id, nextTab),
    (deliveredTab) => navigateTo(topMeta.id, deliveredTab)
  );

  const ws = document.getElementById('workspace');
  ws.innerHTML = '';
  activeHandle = null;

  try {
    switch (topMeta.id) {
      case 'home':
        activeHandle = await mountHome(ws);
        break;
      case 'visa':
        activeHandle = await mountVisaTracker(ws, { selectId });
        break;
      case 'cv_sorter':
        activeHandle = await mountCvSorter(ws, extraOpts);
        break;
      case 'docpacker':
        activeHandle = await mountDocPacker(ws);
        break;
      case 'candidate_lookup':
        activeHandle = await mountCandidateLookup(ws);
        break;
      case 'file_picker':
        activeHandle = await mountFilePicker(ws);
        break;
      case 'cleanup':
        activeHandle = await mountCleanup(ws, targetTab);
        break;
      case 'pdf_desk':
        activeHandle = await mountPdfDesk(ws);
        break;
      case 'extract':
        activeHandle = await mountExtractHub(ws, targetTab);
        break;
      case 'match':
        activeHandle = await mountMatchHub(ws, targetTab);
        break;
      case 'automation':
        activeHandle = await mountAutomationHub(ws, targetTab);
        break;
      default:
        ws.appendChild(el('div', { class: 'card', text: `Unknown tool: ${topMeta.id}` }));
    }
  } catch (err) {
    ws.innerHTML = '';
    ws.appendChild(el('div', { class: 'card' }, [
      el('h3', { text: 'Error loading tool' }),
      el('p', { class: 'muted', text: err.message }),
    ]));
  }
}

async function openSettings(pageId = 'general') {
  closeDetailDrawer();
  store.viewMode = 'settings';
  store.settingsPage = pageId || store.settingsPage || 'general';
  document.getElementById('hub-bar-mount').classList.add('hidden');
  document.getElementById('active-tool-title').textContent = '⚙ Settings';
  document.getElementById('active-tool-desc').textContent = 'Configure tools, appearance, AI, autocomplete, and folders';
  renderNavigation();

  const ws = document.getElementById('workspace');
  ws.innerHTML = '';
  activeHandle = await mountSettings(ws, store.settingsPage);
}

async function triggerSwitchToClassic() {
  const running = (store.jobs || []).filter((j) => j.status === 'running' || j.status === 'queued').length;
  const msg = running
    ? `${running} background job(s) are still running. Switch to Classic UI anyway?`
    : 'Close the Web UI server and open the Classic Desktop (Tkinter) window?';
  if (!(await confirmDialog('Switch to Classic UI', msg, 'Switch to Classic'))) return;
  try {
    await apiPost('/api/system/switch-ui', { mode: 'classic' });
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function triggerQuit() {
  const running = (store.jobs || []).filter((j) => j.status === 'running' || j.status === 'queued').length;
  if (store.settingsSummary?.['window.confirm_exit'] !== false || running > 0) {
    const ok = await confirmDialog('Quit UtilsHub', running ? 'Work is still running. Quit anyway?' : 'Shut down UtilsHub?', 'Quit', true);
    if (!ok) return;
  }
  try {
    await apiPost('/api/system/shutdown', {});
  } catch (err) {
    toast(err.message, 'error');
  }
}

function toggleJobsDrawer(forceOpen = null) {
  const drawer = document.getElementById('jobs-drawer');
  const backdrop = document.getElementById('drawer-backdrop');
  const open = forceOpen !== null ? forceOpen : drawer.classList.contains('hidden');
  drawer.classList.toggle('hidden', !open);
  backdrop.classList.toggle('hidden', !open);
}

function bindShellControls() {
  document.getElementById('btn-toggle-sidebar').onclick = async () => {
    const cur = Boolean(store.settingsSummary['window.sidebar_compact']);
    store.settingsSummary['window.sidebar_compact'] = !cur;
    applyShellPrefs();
    await apiPost('/api/settings/set', { key: 'window.sidebar_compact', value: !cur });
  };

  document.getElementById('btn-cmd-palette').onclick = () => openCommandPalette();
  document.getElementById('btn-jobs-drawer').onclick = () => toggleJobsDrawer();
  document.getElementById('btn-close-jobs-drawer').onclick = () => {
    toggleJobsDrawer(false);
    const dd = document.getElementById('detail-drawer');
    if (dd && !dd.classList.contains('hidden')) document.getElementById('drawer-backdrop')?.classList.remove('hidden');
  };
  document.getElementById('drawer-backdrop').onclick = () => {
    // Persistent detail drawers close strictly via their X button; backdrop only dismisses the Jobs drawer when detail drawer is closed
    const dd = document.getElementById('detail-drawer');
    if (dd && !dd.classList.contains('hidden')) return;
    toggleJobsDrawer(false);
  };
  document.getElementById('btn-cancel-all-jobs').onclick = async () => {
    await apiPost('/api/jobs/cancel-all', {});
    toast('Cancelled all running jobs', 'info');
  };

  document.getElementById('btn-theme-toggle').onclick = async () => {
    const order = ['light', 'dark', 'system'];
    const cur = store.settingsSummary['ui.theme'] || 'system';
    const next = order[(order.indexOf(cur) + 1) % order.length];
    const res = await apiPost('/api/settings/set', { key: 'ui.theme', value: next });
    store.settingsSummary['ui.theme'] = next;
    if (res.palette) { store.palette = res.palette; applyPalette(res.palette); }
    toast(`Theme: ${next}`, 'info', 2000);
  };

  document.getElementById('btn-classic-ui').onclick = triggerSwitchToClassic;
  document.getElementById('btn-settings').onclick = () => openSettings(store.settingsPage || 'general');
  document.getElementById('btn-quit').onclick = triggerQuit;

  // Global keyboard shortcuts
  document.addEventListener('keydown', (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'k') {
      ev.preventDefault();
      openCommandPalette();
    } else if ((ev.ctrlKey || ev.metaKey) && ev.key === ',') {
      ev.preventDefault();
      openSettings(store.settingsPage || 'general');
    } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'q') {
      ev.preventDefault();
      triggerQuit();
    } else if (ev.key === 'F11') {
      ev.preventDefault();
      if (!document.fullscreenElement) document.documentElement.requestFullscreen?.().catch(() => {});
      else document.exitFullscreen?.().catch(() => {});
    } else if (ev.altKey && /^[1-9]$/.test(ev.key)) {
      const idx = Number(ev.key) - 1;
      const vis = (store.tools || []).filter((t) => !t.hidden);
      if (vis[idx]) {
        ev.preventDefault();
        navigateTo(vis[idx].id);
      }
    } else if (ev.altKey && (ev.key === 'ArrowLeft' || ev.key === 'ArrowRight')) {
      const meta = findToolMeta(store.activeTool);
      if (meta?.is_hub && meta.members?.length) {
        ev.preventDefault();
        const curIdx = meta.members.findIndex((m) => m.id === store.activeTab);
        const delta = ev.key === 'ArrowRight' ? 1 : -1;
        const nxt = meta.members[(curIdx + delta + meta.members.length) % meta.members.length];
        if (nxt) navigateTo(meta.id, nxt.id);
      }
    }
  });
}

async function boot() {
  bindShellControls();

  try {
    const bootData = await apiGet('/api/bootstrap');
    applyBootstrap(bootData);
    applyPalette(bootData.palette);
    applyShellPrefs();
    document.getElementById('status-version').textContent = `v${bootData.version || ''}`;
    renderJobsAndLogs();

    subscribe((ev, payload) => {
      if (ev === 'badges' || ev === 'tools_changed') renderNavigation();
      if (ev === 'job' || ev === 'log') renderJobsAndLogs();
      if (ev === 'shell_prefs_changed') applyShellPrefs();
      if (ev === 'open_settings') openSettings(payload.page || 'general');
      if (ev === 'force_navigate') navigateTo(payload.tool, payload.tab || '', payload.select_id || '');
      if (ev === 'tool_update' && activeHandle?.refresh) {
        const curMeta = findToolMeta(store.activeTool);
        const matchesActive = payload.tool === store.activeTool ||
          (curMeta?.is_hub && (curMeta.members || []).some((m) => m.id === payload.tool));
        if (matchesActive) activeHandle.refresh();
      }
    });

    startEvents((tool, tab, selectId) => navigateTo(tool, tab, selectId));

    const urlParams = new URLSearchParams(window.location.search);
    const popupKind = urlParams.get('popup') || '';
    const isWindowMode = urlParams.get('window') === '1' || Boolean(popupKind);
    if (isWindowMode) {
      document.getElementById('app')?.classList.add('standalone-window');
      const quitBtn = document.getElementById('btn-quit');
      if (quitBtn) {
        quitBtn.textContent = '✕ Close';
        quitBtn.title = 'Close popup window';
        quitBtn.onclick = () => window.close();
      }
    }

    if (popupKind === 'preview' && urlParams.get('path')) {
      const p = urlParams.get('path');
      const pg = Number(urlParams.get('page') || 0);
      document.getElementById('active-tool-title').textContent = `📄 ${p.split(/[\\/]/).pop() || 'Document Preview'}`;
      document.getElementById('active-tool-desc').textContent = p;
      const ws = document.getElementById('workspace');
      ws.innerHTML = '';
      const v = createPageViewer({ showTextTab: true, showThumbs: true, defaultThumbsOpen: true, allowRotate: false });
      v.style.flex = '1';
      ws.appendChild(v);
      await v.load(p, { page: pg });
      return;
    }

    if (popupKind === 'cv_compare' && urlParams.get('new_path') && urlParams.get('old_path')) {
      const np = urlParams.get('new_path');
      const op = urlParams.get('old_path');
      document.getElementById('active-tool-title').textContent = '⤢ Side-by-Side Document Compare';
      document.getElementById('active-tool-desc').textContent = `${np.split(/[\\/]/).pop()}  vs  ${op.split(/[\\/]/).pop()}`;
      const ws = document.getElementById('workspace');
      ws.innerHTML = '';
      const vNew = createPageViewer({ showTextTab: true, showThumbs: true, allowRotate: false });
      const vOld = createPageViewer({ showTextTab: true, showThumbs: true, allowRotate: false });
      vNew.style.flex = '1';
      vOld.style.flex = '1';
      ws.appendChild(el('div', { class: 'split-layout', style: { flex: 1, minHeight: 0 } }, [
        el('div', { class: 'split-col' }, [el('span', { class: 'badge info', text: `New: ${np.split(/[\\/]/).pop()}` }), vNew]),
        el('div', { class: 'split-col' }, [el('span', { class: 'badge warn', text: `Stored: ${op.split(/[\\/]/).pop()}` }), vOld]),
      ]));
      await Promise.all([vNew.load(np), vOld.load(op)]);
      return;
    }

    const qTool = urlParams.get('tool');
    const qTab = urlParams.get('tab') || '';
    const qSel = urlParams.get('select_id') || '';
    const qReview = urlParams.get('review') || '';

    const startPref = bootData.settings_summary?.['window.startup_tool'] || 'last';
    const lastTool = bootData.settings_summary?.['window.last_tool'] || 'home';
    const initialTool = qTool || (startPref === 'home' ? 'home' : (startPref === 'last' ? lastTool : startPref));
    await navigateTo(findToolMeta(initialTool) ? initialTool : 'home', qTab, qSel, { reviewIid: qReview });
  } catch (err) {
    const ws = document.getElementById('workspace');
    ws.innerHTML = '';
    ws.appendChild(el('div', { class: 'card' }, [
      el('h2', { text: 'Failed to connect to UtilsHub backend' }),
      el('p', { class: 'muted', text: err.message }),
    ]));
  }
}

boot();
