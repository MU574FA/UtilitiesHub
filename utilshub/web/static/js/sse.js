// Server-Sent Events (/api/events?token=...) subscriber and lifecycle overlay handler.

import { tokenUrl } from './api.js';
import { store, emit } from './state.js';
import { toast } from './modal.js';
import { applyPalette } from './theme.js';
import { apiGet } from './api.js';

let eventSource = null;
let intentionalClose = false;

export function showUiOverlay({ icon = '🖥', title, message, actions = [] }) {
  const ov = document.getElementById('ui-overlay');
  if (!ov) return;
  document.getElementById('ui-overlay-icon').textContent = icon;
  document.getElementById('ui-overlay-title').textContent = title;
  document.getElementById('ui-overlay-msg').textContent = message;
  const actEl = document.getElementById('ui-overlay-actions');
  actEl.innerHTML = '';
  for (const a of actions) actEl.appendChild(a);
  ov.classList.remove('hidden');
}

export function closeEvents() {
  intentionalClose = true;
  if (eventSource) {
    try {
      eventSource.close();
    } catch {
      // ignore
    }
    eventSource = null;
  }
}

function setSseStatus(cls, text) {
  const node = document.getElementById('status-sse');
  if (!node) return;
  node.className = `status-sse ${cls}`;
  node.textContent = text;
}

export function startEvents(onNavigate) {
  closeEvents();
  intentionalClose = false;
  const url = tokenUrl('/api/events');
  eventSource = new EventSource(url);

  eventSource.onopen = () => {
    setSseStatus('ok', '● Connected');
  };

  eventSource.onerror = () => {
    if (intentionalClose) return;
    setSseStatus('warn', '● Reconnecting…');
  };

  eventSource.addEventListener('job', (ev) => {
    try {
      const job = JSON.parse(ev.data);
      const idx = store.jobs.findIndex((j) => j.id === job.id);
      if (idx >= 0) store.jobs[idx] = job;
      else store.jobs.unshift(job);
      if (store.jobs.length > 100) store.jobs.length = 100;
      emit('job', job);
    } catch { /* ignore */ }
  });

  eventSource.addEventListener('log', (ev) => {
    try {
      const entry = JSON.parse(ev.data);
      store.logs.push(entry);
      if (store.logs.length > 500) store.logs.shift();
      emit('log', entry);
    } catch { /* ignore */ }
  });

  eventSource.addEventListener('toast', (ev) => {
    try {
      const t = JSON.parse(ev.data);
      toast(t.message || '', t.level || 'info');
    } catch { /* ignore */ }
  });

  eventSource.addEventListener('badges', (ev) => {
    try {
      store.badges = JSON.parse(ev.data) || {};
      emit('badges', store.badges);
    } catch { /* ignore */ }
  });

  eventSource.addEventListener('navigate', (ev) => {
    try {
      const nav = JSON.parse(ev.data);
      if (onNavigate && nav.tool) {
        onNavigate(nav.tool, nav.tab || '', nav.select_id || '');
      }
      emit('navigate', nav);
    } catch { /* ignore */ }
  });

  eventSource.addEventListener('tool_update', (ev) => {
    try {
      const upd = JSON.parse(ev.data);
      emit('tool_update', upd);
    } catch { /* ignore */ }
  });

  eventSource.addEventListener('settings_changed', async (ev) => {
    try {
      const ch = JSON.parse(ev.data);
      if (ch.key) {
        store.settingsSummary[ch.key] = ch.value;
        store.settingsValues[ch.key] = ch.value;
      }
      if (String(ch.key || '').startsWith('ui.')) {
        const res = await apiGet('/api/theme/palette');
        if (res.palette) {
          store.palette = res.palette;
          applyPalette(res.palette);
        }
      }
      if (String(ch.key || '').startsWith('window.')) {
        emit('shell_prefs_changed', ch);
      }
      emit('settings_changed', ch);
    } catch { /* ignore */ }
  });

  eventSource.addEventListener('ui_mode', (ev) => {
    let data = {};
    try { data = JSON.parse(ev.data); } catch { /* ignore */ }
    closeEvents();
    setSseStatus('err', '● Disconnected');
    if (data.mode === 'classic') {
      showUiOverlay({
        icon: '🖥',
        title: 'Switched to Classic Tkinter UI',
        message: 'The Classic Desktop window is starting. You may close this browser tab.',
      });
    } else {
      showUiOverlay({
        icon: '⏻',
        title: 'Utils Hub Shut Down',
        message: 'The local backend has stopped cleanly. You may close this browser tab.',
      });
    }
  });
}
