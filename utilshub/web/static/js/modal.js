// Modals, confirmation/prompt dialogs, toasts, context menus, and slide-over drawers.

import { el } from './api.js';

export function toast(message, level = 'info', durationMs = 4200) {
  const root = document.getElementById('toast-root');
  if (!root) return;
  const item = el('div', { class: `toast ${level}` }, [
    el('span', { text: String(message || '') }),
    el('button', {
      class: 'btn btn-xs',
      type: 'button',
      text: '✕',
      onClick: () => item.remove(),
    }),
  ]);
  root.appendChild(item);
  if (durationMs > 0) {
    setTimeout(() => {
      if (item.parentNode) item.remove();
    }, durationMs);
  }
}

export function closeModal() {
  const root = document.getElementById('modal-root');
  if (!root) return;
  const layers = root.querySelectorAll(':scope > .modal-layer');
  if (layers.length > 0) {
    const top = layers[layers.length - 1];
    if (typeof top._closeLayer === 'function') {
      top._closeLayer();
    } else {
      top.remove();
      if (!root.querySelector(':scope > .modal-layer')) {
        root.classList.add('hidden');
        root.innerHTML = '';
      }
    }
    return;
  }
  root.classList.add('hidden');
  root.innerHTML = '';
}

export function showModal({
  title,
  body,
  footer = null,
  size = 'md',
  onClose = null,
  closeOnBackdrop = false,
  closeOnEscape = false,
  maximizable = true,
  headerActions = [],
}) {
  const root = document.getElementById('modal-root');
  const sizeCls = size === 'xxl'
    ? 'modal-xxl'
    : size === 'xl'
      ? 'modal-xl'
      : size === 'lg'
        ? 'modal-lg'
        : '';

  const layer = el('div', { class: 'modal-layer' });
  let closed = false;
  let onKey = null;

  const close = () => {
    if (closed) return;
    closed = true;
    if (onKey) {
      document.removeEventListener('keydown', onKey);
      onKey = null;
    }
    layer.remove();
    if (!root.querySelector(':scope > .modal-layer')) {
      root.classList.add('hidden');
      root.innerHTML = '';
    }
    if (onClose) onClose();
  };
  layer._closeLayer = close;

  const card = el('div', { class: `modal-card ${sizeCls}`.trim() });

  const maxBtn = maximizable
    ? el('button', {
        class: 'icon-btn',
        type: 'button',
        title: 'Maximize / Restore',
        text: '⛶',
        onClick: () => {
          const isMax = card.classList.toggle('maximized');
          maxBtn.textContent = isMax ? '🗗' : '⛶';
        },
      })
    : null;

  const closeBtn = el('button', {
    class: 'icon-btn modal-close-btn',
    type: 'button',
    title: 'Close (✕)',
    text: '✕',
    onClick: close,
  });

  const actionNodes = (Array.isArray(headerActions) ? headerActions : [headerActions]).filter(Boolean);

  card.appendChild(el('div', { class: 'modal-header' }, [
    el('h3', { text: title || '' }),
    el('div', { class: 'modal-header-actions' }, [...actionNodes, maxBtn, closeBtn]),
  ]));
  const bodyEl = el('div', { class: 'modal-body' }, body);
  card.appendChild(bodyEl);
  if (footer) card.appendChild(el('div', { class: 'modal-footer' }, footer));

  layer.appendChild(card);
  root.appendChild(layer);
  root.classList.remove('hidden');

  if (closeOnEscape) {
    onKey = (ev) => {
      const layers = root.querySelectorAll(':scope > .modal-layer');
      if (ev.key === 'Escape' && layers[layers.length - 1] === layer) {
        close();
      }
    };
    document.addEventListener('keydown', onKey);
  }
  if (closeOnBackdrop) {
    layer.onclick = (ev) => {
      if (ev.target === layer) close();
    };
  }
  return { card, bodyEl, close };
}

export function confirmDialog(title, message, okLabel = 'Confirm', danger = false) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (val) => {
      if (settled) return;
      settled = true;
      closeModal();
      resolve(val);
    };
    showModal({
      title,
      body: el('p', { style: { margin: '4px 0', whiteSpace: 'pre-wrap' }, text: message }),
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: () => finish(false) }),
        el('button', {
          class: `btn ${danger ? 'btn-danger' : 'btn-primary'}`,
          type: 'button',
          text: okLabel,
          onClick: () => finish(true),
        }),
      ],
      onClose: () => {
        if (!settled) {
          settled = true;
          resolve(false);
        }
      },
    });
  });
}

export function promptDialog(title, label, initialValue = '', placeholder = '') {
  return new Promise((resolve) => {
    let settled = false;
    const inp = el('input', {
      class: 'input',
      type: 'text',
      value: initialValue,
      placeholder,
    });
    const finish = (val) => {
      if (settled) return;
      settled = true;
      closeModal();
      resolve(val);
    };
    inp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') finish(inp.value);
    });
    showModal({
      title,
      body: el('div', { class: 'field-row' }, [
        el('label', { class: 'field-label', text: label }),
        inp,
      ]),
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: () => finish(null) }),
        el('button', { class: 'btn btn-primary', type: 'button', text: 'OK', onClick: () => finish(inp.value) }),
      ],
      onClose: () => {
        if (!settled) {
          settled = true;
          resolve(null);
        }
      },
    });
    setTimeout(() => { inp.focus(); inp.select(); }, 20);
  });
}

export function hideContextMenu() {
  const root = document.getElementById('context-menu-root');
  if (root) {
    root.classList.add('hidden');
    root.innerHTML = '';
  }
}

export function showContextMenu(x, y, items) {
  const root = document.getElementById('context-menu-root');
  if (!root) return;
  root.innerHTML = '';
  for (const it of items) {
    if (!it || it.separator) {
      root.appendChild(el('div', { class: 'ctx-sep' }));
      continue;
    }
    const btn = el('button', {
      class: 'ctx-item',
      type: 'button',
      disabled: Boolean(it.disabled),
      onClick: () => {
        hideContextMenu();
        if (it.action) it.action();
      },
    }, [
      el('span', { text: it.label }),
      it.shortcut ? el('span', { class: 'kbd', text: it.shortcut }) : null,
    ]);
    root.appendChild(btn);
  }
  root.classList.remove('hidden');
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const rect = root.getBoundingClientRect();
  const left = Math.min(x, Math.max(8, vw - rect.width - 8));
  const top = Math.min(y, Math.max(8, vh - rect.height - 8));
  root.style.left = `${left}px`;
  root.style.top = `${top}px`;
}

document.addEventListener('click', (ev) => {
  const root = document.getElementById('context-menu-root');
  if (root && !root.classList.contains('hidden') && !root.contains(ev.target)) {
    hideContextMenu();
  }
});

export function openDetailDrawer(contentEl) {
  const drawer = document.getElementById('detail-drawer');
  const backdrop = document.getElementById('drawer-backdrop');
  if (!drawer) return;
  drawer.innerHTML = '';
  drawer.appendChild(contentEl);
  drawer.classList.remove('hidden');
  if (backdrop) backdrop.classList.remove('hidden');
}

export function closeDetailDrawer() {
  const drawer = document.getElementById('detail-drawer');
  const backdrop = document.getElementById('drawer-backdrop');
  if (drawer) {
    drawer.classList.add('hidden');
    drawer.innerHTML = '';
  }
  const jobsDrawer = document.getElementById('jobs-drawer');
  if (backdrop && (!jobsDrawer || jobsDrawer.classList.contains('hidden'))) {
    backdrop.classList.add('hidden');
  }
}
