// Autocomplete Engine Widget attached via data-ac-field="..." across all forms.

import { el, apiPost } from '../api.js';
import { showContextMenu, toast } from '../modal.js';
import { store, emit } from '../state.js';

export function attachAutocomplete(inputEl, fieldId, { extra = () => [], multiline = false } = {}) {
  if (!inputEl || !fieldId || inputEl.dataset.acAttached === fieldId) return;
  inputEl.dataset.acAttached = fieldId;
  inputEl.setAttribute('data-ac-field', fieldId);

  let popup = null;
  let items = [];
  let activeIdx = 0;
  let curRange = { start: 0, end: 0 };
  let lastUndo = null;
  let debounceTimer = null;

  function hide() {
    if (popup) {
      popup.remove();
      popup = null;
    }
    items = [];
  }

  function renderPopup() {
    if (!items.length) { hide(); return; }
    if (!popup) {
      popup = el('div', { class: 'ac-popup' });
      document.body.appendChild(popup);
    }
    popup.innerHTML = '';
    const rect = inputEl.getBoundingClientRect();
    popup.style.left = `${Math.min(window.innerWidth - 260, Math.max(8, rect.left))}px`;
    popup.style.top = `${Math.min(window.innerHeight - 200, rect.bottom + 3)}px`;
    popup.style.minWidth = `${Math.max(220, Math.min(400, rect.width))}px`;

    items.forEach((it, i) => {
      const row = el('div', {
        class: `ac-item ${i === activeIdx ? 'active' : ''}`,
        onMousedown: (ev) => {
          ev.preventDefault();
          acceptItem(it);
        },
      }, [
        el('span', { class: 'truncate', text: it.label || it.text }),
        el('span', { class: 'badge', text: it.kind === 'shortcut' ? `⚡ ${it.abbr}` : (it.kind || '') }),
      ]);
      popup.appendChild(row);
    });
  }

  function acceptItem(it) {
    const val = inputEl.value;
    const before = val.slice(0, curRange.start);
    const after = val.slice(curRange.end);
    const inserted = it.text || '';
    lastUndo = { prev: val, cursor: inputEl.selectionStart || 0 };
    inputEl.value = before + inserted + after;
    const newPos = before.length + (it.caret != null ? it.caret : inserted.length);
    inputEl.setSelectionRange(newPos, newPos);
    inputEl.dispatchEvent(new Event('input', { bubbles: true }));
    inputEl.dispatchEvent(new Event('change', { bubbles: true }));
    hide();
  }

  async function querySuggestions(force = false) {
    try {
      const res = await apiPost('/api/autocomplete/query', {
        field_id: fieldId,
        text: inputEl.value,
        cursor: inputEl.selectionStart ?? inputEl.value.length,
        extra: extra() || [],
        force,
        multiline,
      });
      if (!res.enabled || !res.result || !res.result.items?.length) {
        hide();
        return;
      }
      curRange = { start: res.result.start, end: res.result.end };
      items = res.result.items;
      activeIdx = 0;
      renderPopup();
    } catch {
      hide();
    }
  }

  inputEl.addEventListener('input', () => {
    clearTimeout(debounceTimer);
    debounceTimer = setTimeout(() => querySuggestions(false), 120);
  });

  inputEl.addEventListener('keydown', async (ev) => {
    if (ev.ctrlKey && ev.code === 'Space') {
      ev.preventDefault();
      querySuggestions(true);
      return;
    }
    if (ev.key === 'Backspace' && lastUndo) {
      inputEl.value = lastUndo.prev;
      inputEl.setSelectionRange(lastUndo.cursor, lastUndo.cursor);
      lastUndo = null;
      ev.preventDefault();
      inputEl.dispatchEvent(new Event('input', { bubbles: true }));
      return;
    }
    lastUndo = null;

    if (popup && items.length) {
      if (ev.key === 'ArrowDown') {
        ev.preventDefault();
        activeIdx = (activeIdx + 1) % items.length;
        renderPopup();
        return;
      }
      if (ev.key === 'ArrowUp') {
        ev.preventDefault();
        activeIdx = (activeIdx - 1 + items.length) % items.length;
        renderPopup();
        return;
      }
      if (ev.key === 'Enter' || ev.key === 'Tab') {
        ev.preventDefault();
        acceptItem(items[activeIdx]);
        return;
      }
      if (ev.key === 'Escape') {
        ev.preventDefault();
        hide();
        return;
      }
    }

    if (ev.key === ' ' || ev.key === 'Tab') {
      try {
        const res = await apiPost('/api/autocomplete/expand', {
          field_id: fieldId,
          text: inputEl.value,
          cursor: inputEl.selectionStart ?? inputEl.value.length,
          multiline,
        });
        if (res.expansion) {
          ev.preventDefault();
          const exp = res.expansion;
          const val = inputEl.value;
          lastUndo = { prev: val, cursor: inputEl.selectionStart || 0 };
          const tail = ev.key === ' ' ? ' ' : '';
          inputEl.value = val.slice(0, exp.start) + exp.text + tail + val.slice(exp.end);
          const pos = exp.start + (exp.caret != null ? exp.caret : exp.text.length) + tail.length;
          inputEl.setSelectionRange(pos, pos);
          inputEl.dispatchEvent(new Event('input', { bubbles: true }));
          inputEl.dispatchEvent(new Event('change', { bubbles: true }));
          hide();
        }
      } catch { /* ignore */ }
    }
  });

  inputEl.addEventListener('blur', () => setTimeout(hide, 150));

  inputEl.addEventListener('contextmenu', (ev) => {
    const start = inputEl.selectionStart ?? 0;
    const end = inputEl.selectionEnd ?? 0;
    const selText = inputEl.value.slice(start, end).trim() || inputEl.value.trim();
    const menu = [
      {
        label: selText ? `Add "${selText.slice(0, 24)}" as keyword` : 'Add value as keyword',
        disabled: !selText,
        action: async () => {
          try {
            await apiPost(`/api/autocomplete/field/${encodeURIComponent(fieldId)}`, { add_keyword: selText });
            toast(`Added keyword to ${fieldId}`, 'ok');
          } catch (err) { toast(err.message, 'error'); }
        },
      },
      {
        label: 'Open Autocomplete Settings…',
        action: () => {
          store.settingsPage = 'autocomplete';
          emit('open_settings', { page: 'autocomplete', fieldId });
        },
      },
    ];
    ev.preventDefault();
    showContextMenu(ev.clientX, ev.clientY, menu);
  });
}

export function scanAndAttachAutocomplete(root = document) {
  const nodes = root.querySelectorAll('[data-ac-field]');
  for (const node of nodes) {
    const fid = node.getAttribute('data-ac-field');
    if (fid) attachAutocomplete(node, fid, { multiline: node.tagName === 'TEXTAREA' });
  }
}
