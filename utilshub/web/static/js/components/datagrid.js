// Reusable interactive DataGrid (sticky header, sort, live filter, selection, keyboard nav, context menu).

import { el } from '../api.js';
import { showContextMenu } from '../modal.js';

export function createDataGrid({
  columns = [],
  rows = [],
  rowKey = (r) => r.id ?? r.path,
  searchable = true,
  searchPlaceholder = 'Filter rows…',
  multiSelect = false,
  selectedKeys = new Set(),
  emptyText = 'No items yet.',
  toolbarExtra = [],
  onSelect = null,
  onDoubleClick = null,
  onToggleCheck = null,
  getContextMenu = null,
  rowClass = null,
} = {}) {
  let sortKey = null;
  let sortAsc = true;
  let query = '';
  let currentRows = Array.isArray(rows) ? rows : [];
  let activeKey = selectedKeys.size ? Array.from(selectedKeys)[0] : null;

  const filterInput = searchable
    ? el('input', {
        class: 'input input-sm',
        type: 'search',
        placeholder: searchPlaceholder,
        style: { maxWidth: '260px' },
        onInput: () => {
          query = filterInput.value.trim().toLowerCase();
          renderBody();
        },
      })
    : null;

  const countLabel = el('span', { class: 'muted', style: { fontSize: '12px' } });
  const thead = el('thead');
  const tbody = el('tbody');
  const table = el('table', { class: 'datagrid', tabindex: '0' }, [thead, tbody]);
  const scrollWrap = el('div', { class: 'datagrid-scroll' }, table);

  const wrap = el('div', { class: 'datagrid-wrap' }, [
    (searchable || toolbarExtra.length)
      ? el('div', { class: 'datagrid-toolbar' }, [
          filterInput,
          countLabel,
          el('div', { class: 'toolbar-spacer' }),
          ...toolbarExtra,
        ])
      : null,
    scrollWrap,
  ]);

  function getFilteredSorted() {
    let list = currentRows;
    if (query) {
      list = list.filter((r) =>
        columns.some((c) => {
          const v = c.value ? c.value(r) : r[c.key];
          return String(v ?? '').toLowerCase().includes(query);
        })
      );
    }
    if (sortKey) {
      const col = columns.find((c) => c.key === sortKey);
      list = [...list].sort((a, b) => {
        const va = col?.sortValue ? col.sortValue(a) : (col?.value ? col.value(a) : a[sortKey]);
        const vb = col?.sortValue ? col.sortValue(b) : (col?.value ? col.value(b) : b[sortKey]);
        if (typeof va === 'number' && typeof vb === 'number') return sortAsc ? va - vb : vb - va;
        return sortAsc
          ? String(va ?? '').localeCompare(String(vb ?? ''), undefined, { numeric: true })
          : String(vb ?? '').localeCompare(String(va ?? ''), undefined, { numeric: true });
      });
    }
    return list;
  }

  function renderHeader() {
    thead.innerHTML = '';
    const tr = el('tr');
    for (const c of columns) {
      const arrow = sortKey === c.key ? (sortAsc ? ' ▲' : ' ▼') : '';
      const th = el('th', {
        style: c.width ? { width: c.width } : undefined,
        text: `${c.label}${arrow}`,
        onClick: () => {
          if (c.sortable === false) return;
          if (sortKey === c.key) sortAsc = !sortAsc;
          else { sortKey = c.key; sortAsc = true; }
          renderHeader();
          renderBody();
        },
      });
      tr.appendChild(th);
    }
    thead.appendChild(tr);
  }

  function renderBody() {
    tbody.innerHTML = '';
    const list = getFilteredSorted();
    countLabel.textContent = `${list.length} item${list.length === 1 ? '' : 's'}`;
    if (!list.length) {
      const tr = el('tr', {}, el('td', { colspan: columns.length, class: 'datagrid-empty', text: emptyText }));
      tbody.appendChild(tr);
      return;
    }
    for (const r of list) {
      const key = String(rowKey(r));
      const isSel = selectedKeys.has(key) || key === activeKey;
      const extraCls = rowClass ? rowClass(r) : '';
      const tr = el('tr', {
        class: `${isSel ? 'selected' : ''} ${extraCls}`.trim(),
        onClick: (ev) => {
          if (multiSelect && (ev.ctrlKey || ev.metaKey)) {
            if (selectedKeys.has(key)) selectedKeys.delete(key);
            else selectedKeys.add(key);
          } else {
            selectedKeys.clear();
            selectedKeys.add(key);
          }
          activeKey = key;
          renderBody();
          if (onSelect) onSelect(r, Array.from(selectedKeys));
        },
        onDblclick: () => {
          if (onDoubleClick) onDoubleClick(r);
        },
        onContextmenu: (ev) => {
          if (!getContextMenu) return;
          ev.preventDefault();
          if (!selectedKeys.has(key)) {
            selectedKeys.clear();
            selectedKeys.add(key);
            activeKey = key;
            renderBody();
            if (onSelect) onSelect(r, Array.from(selectedKeys));
          }
          const items = getContextMenu(r, Array.from(selectedKeys));
          if (items && items.length) showContextMenu(ev.clientX, ev.clientY, items);
        },
      });
      for (const c of columns) {
        const td = el('td', { style: c.align ? { textAlign: c.align } : undefined });
        if (c.render) {
          const out = c.render(r, {
            toggleCheck: () => onToggleCheck && onToggleCheck(r),
          });
          if (out !== undefined && out !== null) {
            td.appendChild(typeof out === 'string' || typeof out === 'number' ? document.createTextNode(String(out)) : out);
          }
        } else {
          td.textContent = String((c.value ? c.value(r) : r[c.key]) ?? '');
        }
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
  }

  table.addEventListener('keydown', (ev) => {
    const list = getFilteredSorted();
    if (!list.length) return;
    const idx = list.findIndex((r) => String(rowKey(r)) === activeKey);
    if (ev.key === 'ArrowDown') {
      ev.preventDefault();
      const next = list[Math.min(list.length - 1, idx + 1)];
      if (next) {
        const k = String(rowKey(next));
        selectedKeys.clear(); selectedKeys.add(k); activeKey = k;
        renderBody();
        onSelect && onSelect(next, [k]);
      }
    } else if (ev.key === 'ArrowUp') {
      ev.preventDefault();
      const prev = list[Math.max(0, idx <= 0 ? 0 : idx - 1)];
      if (prev) {
        const k = String(rowKey(prev));
        selectedKeys.clear(); selectedKeys.add(k); activeKey = k;
        renderBody();
        onSelect && onSelect(prev, [k]);
      }
    } else if (ev.key === ' ' && onToggleCheck && idx >= 0) {
      ev.preventDefault();
      onToggleCheck(list[idx]);
    } else if (ev.key === 'Enter' && onDoubleClick && idx >= 0) {
      ev.preventDefault();
      onDoubleClick(list[idx]);
    }
  });

  renderHeader();
  renderBody();

  wrap.setRows = (newRows, keepSelection = true) => {
    currentRows = Array.isArray(newRows) ? newRows : [];
    if (!keepSelection) {
      selectedKeys.clear();
      activeKey = null;
    }
    renderBody();
  };
  wrap.getSelectedKeys = () => Array.from(selectedKeys);
  return wrap;
}
