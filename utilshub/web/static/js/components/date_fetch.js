// Smart DateFetch dropdown component for DocPacker Joining Date.

import { el, apiPost } from '../api.js';

export function attachDateFetch(inputEl, onPick) {
  let popup = null;
  let timer = null;

  function hide() {
    if (popup) {
      popup.remove();
      popup = null;
    }
  }

  async function inspect(text) {
    const raw = String(text ?? '').trim();
    if (!raw) { hide(); return; }
    try {
      const res = await apiPost('/api/tools/docpacker/date-parse', { text: raw });
      const cands = res.candidates || [];
      hide();
      if (!cands.length) return;
      popup = el('div', { class: 'df-popup', style: { padding: '6px', minWidth: '280px', maxWidth: '420px' } });
      const rect = inputEl.getBoundingClientRect();
      popup.style.left = `${Math.min(window.innerWidth - 320, Math.max(8, rect.left))}px`;
      popup.style.top = `${rect.bottom + 4}px`;

      for (const c of cands) {
        popup.appendChild(el('div', {
          class: 'ac-item',
          onMousedown: (ev) => {
            ev.preventDefault();
            inputEl.value = c.display || c.iso;
            hide();
            onPick && onPick(c);
          },
        }, [
          el('div', {}, [
            el('div', { style: { fontWeight: 600 }, text: `${c.display} (${c.iso})` }),
            c.context ? el('div', { class: 'muted', style: { fontSize: '11px' }, text: c.context }) : null,
          ]),
          el('span', { class: `badge ${c.level || 'info'}`, text: c.visa_tag || '' }),
        ]));
      }
      document.body.appendChild(popup);
    } catch { /* ignore */ }
  }

  inputEl.addEventListener('paste', () => {
    setTimeout(() => inspect(inputEl.value), 10);
  });
  inputEl.addEventListener('input', () => {
    clearTimeout(timer);
    if (inputEl.value.length > 6) {
      timer = setTimeout(() => inspect(inputEl.value), 220);
    } else {
      hide();
    }
  });
  inputEl.addEventListener('blur', () => setTimeout(hide, 150));

  return { inspect, hide };
}
