// Reusable PageViewer component (fit-width/fit-page/zoom +/-, page nav, rotate, thumbnail strip, extracted-text tab).

import { el, apiGet, apiPost, tokenUrl, copyText, openPopupWindow } from '../api.js';
import { toast } from '../modal.js';

export function createPageViewer({
  showTextTab = true,
  showThumbs = true,
  defaultThumbsOpen = false,
  allowRotate = true,
  onRotate = null,
  onTextRendered = null,
} = {}) {
  let state = {
    path: '',
    meta: null,
    page: 0,
    zoomMode: 'width', // 'width' | 'page' | 'custom'
    zoomWidth: 900,
    rotations: {},
    tab: 'visual', // 'visual' | 'text'
    thumbsOpen: Boolean(defaultThumbsOpen),
    textCache: null,
  };

  const pageLabel = el('span', { class: 'muted', style: { fontSize: '12px', whiteSpace: 'nowrap' }, text: '0 / 0' });
  const btnThumbs = showThumbs ? el('button', { class: 'btn btn-xs hidden', type: 'button', text: '📑 Pages', title: 'Toggle page thumbnails' }) : null;
  const btnPrev = el('button', { class: 'btn btn-xs', type: 'button', text: '◀', title: 'Previous page' });
  const btnNext = el('button', { class: 'btn btn-xs', type: 'button', text: '▶', title: 'Next page' });
  const btnFitW = el('button', { class: 'btn btn-xs', type: 'button', text: 'Fit W' });
  const btnFitP = el('button', { class: 'btn btn-xs', type: 'button', text: 'Fit P' });
  const btnZOut = el('button', { class: 'btn btn-xs', type: 'button', text: '−' });
  const btnZIn = el('button', { class: 'btn btn-xs', type: 'button', text: '+' });
  const btnRotL = allowRotate ? el('button', { class: 'btn btn-xs', type: 'button', text: '⟲', title: 'Rotate -90°' }) : null;
  const btnRotR = allowRotate ? el('button', { class: 'btn btn-xs', type: 'button', text: '⟳', title: 'Rotate +90°' }) : null;
  const btnPopWin = el('button', { class: 'btn btn-xs', type: 'button', text: '⤢ Window', title: 'Open preview in new browser window' });
  const btnOpen = el('button', { class: 'btn btn-xs', type: 'button', text: '↗ Open', title: 'Open externally' });

  const tabVisualBtn = el('button', { class: 'seg-tab active', type: 'button', text: 'Preview' });
  const tabTextBtn = showTextTab ? el('button', { class: 'seg-tab', type: 'button', text: 'Text' }) : null;
  const tabBar = el('div', { class: 'seg-tabs' }, [tabVisualBtn, tabTextBtn]);

  const toolbar = el('div', { class: 'viewer-toolbar' }, [
    btnThumbs,
    btnPrev,
    pageLabel,
    btnNext,
    btnFitW,
    btnFitP,
    btnZOut,
    btnZIn,
    btnRotL,
    btnRotR,
    el('div', { class: 'toolbar-spacer' }),
    tabBar,
    btnPopWin,
    btnOpen,
  ]);

  const thumbsEl = el('div', { class: 'viewer-thumbs hidden' });
  const imgEl = el('img', { alt: 'Page preview', class: 'hidden' });
  const emptyMsg = el('div', { class: 'muted', style: { margin: 'auto', padding: '20px', textAlign: 'center' }, text: 'Select a document to preview.' });
  const canvasWrap = el('div', { class: 'viewer-canvas-wrap fit-width' }, [emptyMsg, imgEl]);
  const textWrap = el('div', { class: 'viewer-text-wrap hidden' });
  const bodyEl = el('div', { class: 'viewer-body' }, [thumbsEl, canvasWrap, textWrap]);
  const root = el('div', { class: 'viewer-box' }, [toolbar, bodyEl]);

  function currentRot() {
    return Number(state.rotations[state.page] || 0) % 360;
  }

  function renderPageImage() {
    if (!state.path || !state.meta || !state.meta.visual) {
      imgEl.classList.add('hidden');
      emptyMsg.classList.remove('hidden');
      emptyMsg.textContent = state.meta?.error || (state.path ? 'Visual preview unavailable for this file type.' : 'Select a document to preview.');
      pageLabel.textContent = state.meta ? `0 / ${state.meta.pages || 0}` : '0 / 0';
      return;
    }
    const pages = Math.max(1, state.meta.pages || 1);
    state.page = Math.max(0, Math.min(pages - 1, state.page));
    pageLabel.textContent = `${state.page + 1} / ${pages}`;
    btnPrev.disabled = state.page <= 0;
    btnNext.disabled = state.page >= pages - 1;

    canvasWrap.className = 'viewer-canvas-wrap ' + (state.zoomMode === 'page' ? 'fit-page' : (state.zoomMode === 'width' ? 'fit-width' : ''));
    const reqWidth = state.zoomMode === 'custom' ? state.zoomWidth : 1050;
    const qs = new URLSearchParams({
      path: state.path,
      page: String(state.page),
      width: String(reqWidth),
      rot: String(currentRot()),
      fmt: 'png',
    });
    imgEl.src = tokenUrl(`/api/preview/page?${qs.toString()}`);
    if (state.zoomMode === 'custom') {
      imgEl.style.width = `${state.zoomWidth}px`;
    } else {
      imgEl.style.width = '';
    }
    imgEl.classList.remove('hidden');
    emptyMsg.classList.add('hidden');

    for (const ch of thumbsEl.children) {
      ch.classList.toggle('active', Number(ch.dataset.page) === state.page);
    }
  }

  function renderThumbs() {
    thumbsEl.innerHTML = '';
    const hasMulti = Boolean(showThumbs && state.meta?.visual && (state.meta.pages || 0) > 1);
    if (btnThumbs) {
      btnThumbs.classList.toggle('hidden', !hasMulti);
      btnThumbs.classList.toggle('btn-primary', Boolean(hasMulti && state.thumbsOpen));
    }
    if (!hasMulti || !state.thumbsOpen || state.tab !== 'visual') {
      thumbsEl.classList.add('hidden');
      return;
    }
    thumbsEl.classList.remove('hidden');
    const count = Math.min(state.meta.pages, 60);
    for (let i = 0; i < count; i++) {
      const qs = new URLSearchParams({
        path: state.path,
        page: String(i),
        size: '110',
        rot: String(Number(state.rotations[i] || 0) % 360),
        fmt: 'jpeg',
      });
      const tile = el('div', {
        class: `viewer-thumb ${i === state.page ? 'active' : ''}`,
        dataset: { page: i },
        onClick: () => {
          state.page = i;
          renderPageImage();
        },
      }, [
        el('img', { src: tokenUrl(`/api/preview/thumb?${qs.toString()}`), loading: 'lazy', alt: `p.${i + 1}` }),
        el('div', { class: 'muted', style: { fontSize: '11px' }, text: `p.${i + 1}` }),
      ]);
      thumbsEl.appendChild(tile);
    }
  }

  async function loadText() {
    if (!state.path) return;
    if (state.textCache !== null) {
      textWrap.textContent = state.textCache || '(no text extracted)';
      onTextRendered && onTextRendered(textWrap, state.textCache);
      return;
    }
    textWrap.textContent = 'Reading text…';
    try {
      const res = await apiGet(`/api/preview/text?path=${encodeURIComponent(state.path)}&ocr=0`);
      state.textCache = res.text || '';
      textWrap.textContent = state.textCache || '(no text layer found)';
      onTextRendered && onTextRendered(textWrap, state.textCache);
    } catch (err) {
      textWrap.textContent = err.message;
    }
  }

  function switchTab(tab) {
    state.tab = tab;
    tabVisualBtn.classList.toggle('active', tab === 'visual');
    if (tabTextBtn) tabTextBtn.classList.toggle('active', tab === 'text');
    canvasWrap.classList.toggle('hidden', tab !== 'visual');
    thumbsEl.classList.toggle('hidden', tab !== 'visual' || !showThumbs || !state.thumbsOpen || !state.meta?.visual || (state.meta?.pages || 0) <= 1);
    textWrap.classList.toggle('hidden', tab !== 'text');
    if (tab === 'text') loadText();
  }

  tabVisualBtn.onclick = () => switchTab('visual');
  if (tabTextBtn) tabTextBtn.onclick = () => switchTab('text');
  if (btnThumbs) {
    btnThumbs.onclick = () => {
      state.thumbsOpen = !state.thumbsOpen;
      renderThumbs();
    };
  }
  btnPopWin.onclick = () => {
    if (!state.path) return;
    openPopupWindow(`/?popup=preview&path=${encodeURIComponent(state.path)}&page=${state.page}`, `uh_preview_${Date.now()}`, 1180, 860);
  };

  btnPrev.onclick = () => { if (state.page > 0) { state.page--; renderPageImage(); } };
  btnNext.onclick = () => { if (state.meta && state.page < state.meta.pages - 1) { state.page++; renderPageImage(); } };
  btnFitW.onclick = () => { state.zoomMode = 'width'; renderPageImage(); };
  btnFitP.onclick = () => { state.zoomMode = 'page'; renderPageImage(); };
  btnZOut.onclick = () => { state.zoomMode = 'custom'; state.zoomWidth = Math.max(240, state.zoomWidth - 160); renderPageImage(); };
  btnZIn.onclick = () => { state.zoomMode = 'custom'; state.zoomWidth = Math.min(2600, state.zoomWidth + 160); renderPageImage(); };

  function rotateBy(delta) {
    if (!state.path) return;
    const next = ((currentRot() + delta) % 360 + 360) % 360;
    state.rotations[state.page] = next;
    renderPageImage();
    renderThumbs();
    onRotate && onRotate(state.page, next, { ...state.rotations });
  }
  if (btnRotL) btnRotL.onclick = () => rotateBy(-90);
  if (btnRotR) btnRotR.onclick = () => rotateBy(90);

  btnOpen.onclick = async () => {
    if (!state.path) return;
    try {
      await apiPost('/api/fs/open', { path: state.path });
    } catch (err) {
      toast(err.message, 'error');
    }
  };

  root.load = async (path, { page = 0, rotations = {}, text = null } = {}) => {
    state.path = path || '';
    state.page = page || 0;
    state.rotations = { ...rotations };
    state.textCache = text;
    state.meta = null;
    if (!state.path) {
      renderPageImage();
      renderThumbs();
      textWrap.textContent = '';
      return;
    }
    try {
      state.meta = await apiGet(`/api/preview/meta?path=${encodeURIComponent(state.path)}`);
      renderThumbs();
      renderPageImage();
      if (state.tab === 'text') loadText();
    } catch (err) {
      state.meta = { visual: false, pages: 0, error: err.message };
      renderPageImage();
    }
  };

  root.setPage = (p) => { state.page = p; renderPageImage(); };
  root.getRotations = () => ({ ...state.rotations });
  root.getTextContainer = () => textWrap;
  root.setText = (txt) => {
    state.textCache = txt ?? '';
    textWrap.textContent = state.textCache || '(no text)';
    onTextRendered && onTextRendered(textWrap, state.textCache);
  };
  root.switchTab = switchTab;
  root.copyCurrentText = () => copyText(state.textCache || textWrap.textContent || '');
  return root;
}
