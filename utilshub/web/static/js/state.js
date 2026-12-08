// Lightweight reactive application state & pub/sub store.

export const store = {
  appName: 'Utils Hub',
  version: '',
  dataDir: '',
  palette: {},
  tools: [],
  visibleIds: [],
  hiddenIds: [],
  order: [],
  badges: {},
  jobs: [],
  logs: [],
  settingsSummary: {},
  settingsSchema: null,
  settingsValues: {},
  settingsIsDefault: {},
  activeTool: 'home',
  activeTab: '',
  selectId: '',
  viewMode: 'tool', // 'tool' | 'settings'
  settingsPage: 'general',
  toolHandlers: new Map(),
  listeners: new Set(),
};

export function subscribe(fn) {
  store.listeners.add(fn);
  return () => store.listeners.delete(fn);
}

export function emit(event, payload = {}) {
  for (const fn of Array.from(store.listeners)) {
    try {
      fn(event, payload);
    } catch (e) {
      console.error('Store listener error', e);
    }
  }
}

export function findToolMeta(id) {
  for (const t of store.tools) {
    if (t.id === id) return t;
    if (t.is_hub && Array.isArray(t.members)) {
      const m = t.members.find((x) => x.id === id);
      if (m) return { ...m, host_id: t.id };
    }
  }
  return null;
}

export function applyBootstrap(data) {
  store.appName = data.app_name || 'Utils Hub';
  store.version = data.version || '';
  store.dataDir = data.data_dir || '';
  store.palette = data.palette || {};
  store.tools = data.tools || [];
  store.visibleIds = data.visible_ids || [];
  store.hiddenIds = data.hidden_ids || [];
  store.order = data.order || [];
  store.badges = data.badges || {};
  store.jobs = data.jobs || [];
  store.logs = data.logs || [];
  store.settingsSummary = data.settings_summary || {};
  emit('bootstrap', data);
}

export function applyToolsSnapshot(snap) {
  if (!snap) return;
  if (Array.isArray(snap.tools)) store.tools = snap.tools;
  if (Array.isArray(snap.visible_ids)) store.visibleIds = snap.visible_ids;
  if (Array.isArray(snap.hidden_ids)) store.hiddenIds = snap.hidden_ids;
  if (Array.isArray(snap.order)) store.order = snap.order;
  emit('tools_changed', snap);
}
