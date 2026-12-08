// Ctrl+K Command Palette with fuzzy search over /api/commands and execution via /api/commands/run.

import { el, apiGet, apiPost } from '../api.js';
import { showModal, toast } from '../modal.js';
import { store, emit } from '../state.js';
import { applyPalette } from '../theme.js';

function fuzzyScore(cmd, q) {
  if (!q) return 1;
  const hay = `${cmd.title} ${cmd.group} ${cmd.keywords || ''} ${cmd.id}`.toLowerCase();
  const terms = q.toLowerCase().split(/\s+/).filter(Boolean);
  let score = 0;
  for (const t of terms) {
    const idx = hay.indexOf(t);
    if (idx < 0) return 0;
    score += (cmd.title.toLowerCase().includes(t) ? 10 : 3) + (idx === 0 ? 5 : 0);
  }
  return score;
}

export async function openCommandPalette() {
  let commands = [];
  try {
    const res = await apiGet('/api/commands');
    commands = res.commands || [];
  } catch (err) {
    toast(err.message, 'error');
    return;
  }

  let activeIdx = 0;
  let filtered = commands.slice(0, 60);

  const searchInput = el('input', {
    class: 'input',
    type: 'search',
    placeholder: 'Type a command, tool, or settings page…',
  });
  const listEl = el('div', { class: 'palette-list' });

  const { close } = showModal({
    title: 'Command Palette',
    body: [
      el('div', { class: 'palette-input-wrap', style: { padding: '0 0 10px 0', borderBottom: '1px solid var(--line)' } }, searchInput),
      listEl,
    ],
    size: 'md',
    closeOnBackdrop: true,
    closeOnEscape: true,
    maximizable: false,
  });

  async function runCmd(cmd) {
    close();
    try {
      const res = await apiPost('/api/commands/run', { id: cmd.id });
      if (res.action === 'open_settings') {
        emit('open_settings', { page: res.page || 'general' });
      } else if (res.action === 'theme') {
        const pal = await apiGet('/api/theme/palette');
        if (pal.palette) { store.palette = pal.palette; applyPalette(pal.palette); }
      } else if (res.action === 'unhide') {
        const snap = await apiGet('/api/tools');
        store.tools = snap.tools || store.tools;
        store.visibleIds = snap.visible_ids || store.visibleIds;
        store.hiddenIds = snap.hidden_ids || store.hiddenIds;
        emit('tools_changed', snap);
        toast(`Shown ${cmd.title}`, 'ok');
      } else if (res.action === 'navigate' && res.navigate) {
        emit('force_navigate', res.navigate);
      } else if (res.result?.navigate) {
        emit('force_navigate', res.result.navigate);
      } else {
        toast(`Executed: ${cmd.title}`, 'ok');
      }
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  function render() {
    listEl.innerHTML = '';
    if (!filtered.length) {
      listEl.appendChild(el('div', { class: 'datagrid-empty', text: 'No matching commands' }));
      return;
    }
    filtered.forEach((cmd, i) => {
      const btn = el('button', {
        class: `palette-item ${i === activeIdx ? 'active' : ''}`,
        type: 'button',
        onClick: () => runCmd(cmd),
      }, [
        el('div', {}, [
          el('div', { style: { fontWeight: 600 }, text: cmd.title }),
          el('div', { class: 'muted', style: { fontSize: '11.5px' }, text: cmd.group || cmd.id }),
        ]),
        cmd.shortcut ? el('span', { class: 'kbd', text: cmd.shortcut }) : null,
      ]);
      listEl.appendChild(btn);
    });
  }

  searchInput.addEventListener('input', () => {
    const q = searchInput.value.trim();
    filtered = commands
      .map((c) => ({ c, s: fuzzyScore(c, q) }))
      .filter((x) => x.s > 0)
      .sort((a, b) => b.s - a.s)
      .slice(0, 60)
      .map((x) => x.c);
    activeIdx = 0;
    render();
  });

  searchInput.addEventListener('keydown', (ev) => {
    if (ev.key === 'ArrowDown') {
      ev.preventDefault();
      if (filtered.length) { activeIdx = (activeIdx + 1) % filtered.length; render(); }
    } else if (ev.key === 'ArrowUp') {
      ev.preventDefault();
      if (filtered.length) { activeIdx = (activeIdx - 1 + filtered.length) % filtered.length; render(); }
    } else if (ev.key === 'Enter' && filtered[activeIdx]) {
      ev.preventDefault();
      runCmd(filtered[activeIdx]);
    }
  });

  render();
  setTimeout(() => searchInput.focus(), 20);
}
