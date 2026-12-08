// Multi-source path picker (OS native picker subprocess + built-in Server Directory Browser + HTML5 drag-drop upload + path autocomplete).

import { el, apiGet, apiPost, apiUpload } from '../api.js';
import { showModal, toast } from '../modal.js';

export async function uploadBrowserFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return [];
  const fd = new FormData();
  for (const f of files) {
    fd.append('file', f, f.webkitRelativePath || f.name);
  }
  const res = await apiUpload('/api/fs/upload', fd);
  return res.paths || [];
}

export async function pickFiles({ title = 'Choose files', initialdir = '', multiple = true, filetypes = null } = {}) {
  try {
    const res = await apiPost('/api/fs/pick-files', { title, initialdir, multiple, filetypes });
    if (res.unavailable) {
      return await openDirectoryBrowser({ mode: 'files', title, initialPath: initialdir, multiple });
    }
    return res.cancelled ? [] : (res.paths || []);
  } catch {
    return await openDirectoryBrowser({ mode: 'files', title, initialPath: initialdir, multiple });
  }
}

export async function pickFolder({ title = 'Choose folder', initialdir = '' } = {}) {
  try {
    const res = await apiPost('/api/fs/pick-folder', { title, initialdir });
    if (res.unavailable) {
      const sel = await openDirectoryBrowser({ mode: 'folder', title, initialPath: initialdir });
      return sel[0] || '';
    }
    return res.cancelled ? '' : (res.path || '');
  } catch {
    const sel = await openDirectoryBrowser({ mode: 'folder', title, initialPath: initialdir });
    return sel[0] || '';
  }
}

export async function pickSave({ title = 'Save file', initialdir = '', initialfile = '', defaultextension = '', filetypes = null } = {}) {
  try {
    const res = await apiPost('/api/fs/pick-save', { title, initialdir, initialfile, defaultextension, filetypes });
    if (res.unavailable) return '';
    return res.cancelled ? '' : (res.path || '');
  } catch {
    return '';
  }
}

export function openDirectoryBrowser({ mode = 'files', title = 'Browse Server Files', initialPath = '', multiple = true, filter = '' } = {}) {
  return new Promise((resolve) => {
    let settled = false;
    let curPath = initialPath || '';
    let selected = new Set();

    const finish = (vals) => {
      if (settled) return;
      settled = true;
      close();
      resolve(vals);
    };

    const pathInput = el('input', { class: 'input input-sm', type: 'text', value: curPath, placeholder: 'Path or leave blank for roots' });
    const searchInput = el('input', { class: 'input input-sm', type: 'search', placeholder: 'Filter…' });
    const listBox = el('div', { style: { maxHeight: '340px', overflowY: 'auto', border: '1px solid var(--line)', borderRadius: 'var(--radius)' } });
    const upBtn = el('button', { class: 'btn btn-sm', type: 'button', text: '⬆ Up' });

    let parentPath = '';
    async function load(p = '') {
      curPath = p;
      pathInput.value = p;
      selected.clear();
      try {
        const qs = new URLSearchParams();
        if (p) qs.set('path', p);
        if (filter) qs.set('filter', filter);
        if (searchInput.value.trim()) qs.set('q', searchInput.value.trim());
        const data = await apiGet(`/api/fs/list?${qs.toString()}`);
        parentPath = data.parent || '';
        upBtn.disabled = data.is_roots;
        listBox.innerHTML = '';
        const entries = data.entries || [];
        if (!entries.length) {
          listBox.appendChild(el('div', { class: 'datagrid-empty', text: 'Empty folder' }));
          return;
        }
        for (const e of entries) {
          const isSel = selected.has(e.path);
          const row = el('div', {
            class: 'ac-item',
            style: { padding: '6px 10px', background: isSel ? 'var(--accent-soft)' : '' },
            onClick: () => {
              if (e.is_dir && mode === 'files') {
                load(e.path);
                return;
              }
              if (e.is_dir && mode === 'folder') {
                selected = new Set([e.path]);
                loadHighlight();
                return;
              }
              if (!e.is_dir && mode === 'files') {
                if (!multiple) selected.clear();
                if (selected.has(e.path)) selected.delete(e.path);
                else selected.add(e.path);
                loadHighlight();
              }
            },
            onDblclick: () => {
              if (e.is_dir) load(e.path);
              else if (mode === 'files') finish([e.path]);
            },
          }, [
            el('span', { text: `${e.is_dir ? '📁' : '📄'} ${e.name}` }),
            el('span', { class: 'muted', style: { fontSize: '11.5px' }, text: e.is_dir ? 'Folder' : (e.ext || '') }),
          ]);
          row.dataset.path = e.path;
          listBox.appendChild(row);
        }
      } catch (err) {
        toast(err.message, 'error');
      }
    }

    function loadHighlight() {
      for (const ch of listBox.children) {
        ch.style.background = selected.has(ch.dataset.path) ? 'var(--accent-soft)' : '';
      }
    }

    upBtn.onclick = () => load(parentPath);
    pathInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') load(pathInput.value.trim()); });
    searchInput.addEventListener('input', () => load(curPath));

    const body = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } }, [
      el('div', { class: 'toolbar' }, [
        upBtn,
        el('button', { class: 'btn btn-sm', type: 'button', text: '🏠 Roots', onClick: () => load('') }),
        el('div', { style: { flex: 1 } }, pathInput),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Go', onClick: () => load(pathInput.value.trim()) }),
      ]),
      searchInput,
      listBox,
    ]);

    const { close } = showModal({
      title,
      size: 'lg',
      body,
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: () => finish([]) }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: mode === 'folder' ? 'Select Folder' : 'Select',
          onClick: () => {
            if (mode === 'folder') {
              const chosen = Array.from(selected)[0] || curPath;
              finish(chosen ? [chosen] : []);
            } else {
              finish(Array.from(selected));
            }
          },
        }),
      ],
      onClose: () => {
        if (!settled) {
          settled = true;
          resolve([]);
        }
      },
    });
    load(curPath);
  });
}

export function attachPathAutocomplete(input, { dirsOnly = false } = {}) {
  let popup = null;
  let timer = null;
  function hide() {
    if (popup) { popup.remove(); popup = null; }
  }
  input.addEventListener('input', () => {
    clearTimeout(timer);
    const val = input.value;
    if (!val || val.length < 2) { hide(); return; }
    timer = setTimeout(async () => {
      try {
        const res = await apiGet(`/api/fs/complete?prefix=${encodeURIComponent(val)}&dirs_only=${dirsOnly ? 1 : 0}&limit=15`);
        const items = res.items || [];
        hide();
        if (!items.length || document.activeElement !== input) return;
        popup = el('div', { class: 'ac-popup' });
        const rect = input.getBoundingClientRect();
        popup.style.left = `${rect.left}px`;
        popup.style.top = `${rect.bottom + 2}px`;
        popup.style.minWidth = `${Math.max(220, rect.width)}px`;
        for (const it of items) {
          popup.appendChild(el('div', {
            class: 'ac-item',
            onMousedown: (ev) => {
              ev.preventDefault();
              input.value = it.path;
              input.dispatchEvent(new Event('change', { bubbles: true }));
              hide();
            },
          }, [
            el('span', { text: `${it.is_dir ? '📁' : '📄'} ${it.name}` }),
          ]));
        }
        document.body.appendChild(popup);
      } catch { /* ignore */ }
    }, 180);
  });
  input.addEventListener('blur', () => setTimeout(hide, 150));
}

export function createPathPickerInput({ value = '', placeholder = '', kind = 'folder', onChange = null } = {}) {
  const inp = el('input', { class: 'input input-sm', type: 'text', value: value || '', placeholder });
  attachPathAutocomplete(inp, { dirsOnly: kind === 'folder' });
  inp.addEventListener('change', () => onChange && onChange(inp.value.trim()));

  const btnOs = el('button', {
    class: 'btn btn-sm',
    type: 'button',
    title: 'Native OS picker',
    text: 'Browse…',
    onClick: async () => {
      let chosen = '';
      if (kind === 'folder') {
        chosen = await pickFolder({ initialdir: inp.value.trim() });
      } else if (kind === 'save' || kind === 'append') {
        chosen = await pickSave({ initialdir: inp.value.trim() });
      } else {
        const list = await pickFiles({ initialdir: inp.value.trim(), multiple: false });
        chosen = list[0] || '';
      }
      if (chosen) {
        inp.value = chosen;
        onChange && onChange(chosen);
      }
    },
  });

  const btnServer = el('button', {
    class: 'btn btn-sm',
    type: 'button',
    title: 'Browse server filesystem',
    text: '📁',
    onClick: async () => {
      const list = await openDirectoryBrowser({
        mode: kind === 'folder' ? 'folder' : 'files',
        initialPath: inp.value.trim(),
        multiple: false,
      });
      if (list[0]) {
        inp.value = list[0];
        onChange && onChange(list[0]);
      }
    },
  });

  const wrap = el('div', { class: 'input-group' }, [inp, btnOs, btnServer]);
  wrap.input = inp;
  return wrap;
}

export function createDropZone({
  title = 'Drop files or folders here',
  subtitle = 'Drag & drop from your desktop, pick via native dialog, or browse server folders',
  allowFolders = true,
  multiple = true,
  onPaths,
  extraButtons = [],
} = {}) {
  const fileInput = el('input', { type: 'file', multiple, class: 'hidden' });
  const folderInput = el('input', { type: 'file', multiple: true, webkitdirectory: '', class: 'hidden' });

  fileInput.onchange = async () => {
    if (!fileInput.files?.length) return;
    try {
      const paths = await uploadBrowserFiles(fileInput.files);
      if (paths.length) await onPaths(paths);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      fileInput.value = '';
    }
  };
  folderInput.onchange = async () => {
    if (!folderInput.files?.length) return;
    try {
      const paths = await uploadBrowserFiles(folderInput.files);
      if (paths.length) await onPaths(paths);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      folderInput.value = '';
    }
  };

  const dz = el('div', { class: 'dropzone' }, [
    el('div', { style: { fontWeight: 600, fontSize: '14px' }, text: title }),
    el('div', { class: 'muted', style: { fontSize: '12px', marginTop: '4px' }, text: subtitle }),
    el('div', { class: 'dropzone-actions' }, [
      el('button', {
        class: 'btn btn-primary btn-sm',
        type: 'button',
        text: '+ Add files…',
        onClick: async () => {
          const paths = await pickFiles({ multiple });
          if (paths.length) await onPaths(paths);
        },
      }),
      allowFolders
        ? el('button', {
            class: 'btn btn-sm',
            type: 'button',
            text: '📁 Add folder…',
            onClick: async () => {
              const p = await pickFolder();
              if (p) await onPaths([p]);
            },
          })
        : null,
      el('button', {
        class: 'btn btn-sm',
        type: 'button',
        text: '⬆ Upload from browser',
        onClick: () => fileInput.click(),
      }),
      ...extraButtons,
    ]),
    fileInput,
    folderInput,
  ]);

  dz.addEventListener('dragover', (e) => {
    e.preventDefault();
    dz.classList.add('drag-active');
  });
  dz.addEventListener('dragleave', () => dz.classList.remove('drag-active'));
  dz.addEventListener('drop', async (e) => {
    e.preventDefault();
    dz.classList.remove('drag-active');
    const files = e.dataTransfer?.files;
    if (files && files.length) {
      try {
        const paths = await uploadBrowserFiles(files);
        if (paths.length) await onPaths(paths);
      } catch (err) {
        toast(err.message, 'error');
      }
      return;
    }
    const text = e.dataTransfer?.getData('text/plain') || '';
    const lines = text.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    if (lines.length) await onPaths(lines);
  });

  return dz;
}
