// Floating Text-Selection Assignment Popover + Right-Click Assign Menu (CV Sorter, Screenshot, Badge Extractor).

import { el } from '../api.js';
import { showContextMenu } from '../modal.js';

export function attachSelectionPopover(containerEl, getFields, onAssign) {
  let pop = null;

  function hide() {
    if (pop) {
      pop.remove();
      pop = null;
    }
  }

  function getSelectedText() {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed) return '';
    if (!containerEl.contains(sel.anchorNode)) return '';
    return sel.toString().trim();
  }

  function showAtSelection() {
    hide();
    const txt = getSelectedText();
    if (!txt) return;
    const sel = window.getSelection();
    const range = sel.getRangeAt(0);
    const rect = range.getBoundingClientRect();
    const fields = getFields() || [];
    if (!fields.length) return;

    pop = el('div', { class: 'sel-popover' });
    for (const f of fields.slice(0, 6)) {
      pop.appendChild(el('button', {
        class: 'btn btn-xs',
        type: 'button',
        text: `Set ${f.label}`,
        onMousedown: (ev) => {
          ev.preventDefault();
          onAssign(f.key, txt, false);
          hide();
        },
      }));
      if (f.multiple) {
        pop.appendChild(el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: `+ ${f.label}`,
          onMousedown: (ev) => {
            ev.preventDefault();
            onAssign(f.key, txt, true);
            hide();
          },
        }));
      }
    }
    document.body.appendChild(pop);
    const pRect = pop.getBoundingClientRect();
    const top = Math.max(8, rect.top - pRect.height - 6);
    const left = Math.min(window.innerWidth - pRect.width - 8, Math.max(8, rect.left));
    pop.style.top = `${top}px`;
    pop.style.left = `${left}px`;
  }

  containerEl.addEventListener('mouseup', () => setTimeout(showAtSelection, 10));
  containerEl.addEventListener('keyup', () => setTimeout(showAtSelection, 10));
  containerEl.addEventListener('contextmenu', (ev) => {
    const txt = getSelectedText();
    if (!txt) return;
    ev.preventDefault();
    hide();
    const fields = getFields() || [];
    const items = [];
    for (const f of fields) {
      items.push({ label: `Set as ${f.label}`, action: () => onAssign(f.key, txt, false) });
      if (f.multiple) {
        items.push({ label: `Add to ${f.label}`, action: () => onAssign(f.key, txt, true) });
      }
    }
    if (items.length) showContextMenu(ev.clientX, ev.clientY, items);
  });

  document.addEventListener('mousedown', (ev) => {
    if (pop && !pop.contains(ev.target) && !containerEl.contains(ev.target)) {
      hide();
    }
  });

  return { hide };
}
