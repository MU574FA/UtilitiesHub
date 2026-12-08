// Core HTTP API client, session token management, and clipboard/download helpers.

let _token = '';

export function getToken() {
  if (!_token) {
    const meta = document.querySelector('meta[name="utilshub-token"]');
    _token = meta ? (meta.getAttribute('content') || '').trim() : '';
  }
  return _token;
}

export function tokenUrl(url) {
  const tok = getToken();
  if (!tok || !url) return url;
  const sep = url.includes('?') ? '&' : '?';
  if (url.includes('token=')) return url;
  return `${url}${sep}token=${encodeURIComponent(tok)}`;
}

export function escHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = v;
    else if (k === 'html') node.innerHTML = v;
    else if (k === 'style' && typeof v === 'object') Object.assign(node.style, v);
    else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2).toLowerCase(), v);
    else if (k === 'dataset' && typeof v === 'object') Object.assign(node.dataset, v);
    else node.setAttribute(k, v === true ? '' : String(v));
  }
  const list = Array.isArray(children) ? children : [children];
  for (const ch of list) {
    if (ch === undefined || ch === null || ch === false) continue;
    node.appendChild(typeof ch === 'string' || typeof ch === 'number' ? document.createTextNode(String(ch)) : ch);
  }
  return node;
}

export async function apiFetch(url, opts = {}) {
  const headers = new Headers(opts.headers || {});
  const tok = getToken();
  if (tok) headers.set('X-UtilsHub-Token', tok);
  let body = opts.body;
  if (body && typeof body === 'object' && !(body instanceof FormData) && !(body instanceof Blob)) {
    if (!headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
    body = JSON.stringify(body);
  }
  const resp = await fetch(url, { ...opts, headers, body });
  const ctype = (resp.headers.get('Content-Type') || '').toLowerCase();
  if (ctype.includes('application/json')) {
    const data = await resp.json();
    if (!resp.ok || data?.ok === false) {
      const err = new Error(data?.error || `HTTP ${resp.status}`);
      err.status = resp.status;
      err.code = data?.code || '';
      err.data = data;
      throw err;
    }
    return data;
  }
  if (!resp.ok) {
    const txt = await resp.text();
    const err = new Error(txt || `HTTP ${resp.status}`);
    err.status = resp.status;
    throw err;
  }
  return resp;
}

export const apiGet = (url) => apiFetch(url, { method: 'GET' });
export const apiPost = (url, body = {}) => apiFetch(url, { method: 'POST', body });
export const apiPut = (url, body = {}) => apiFetch(url, { method: 'PUT', body });
export const apiDelete = (url, body = undefined) => apiFetch(url, { method: 'DELETE', body });

export async function apiUpload(url, formData) {
  const headers = new Headers();
  const tok = getToken();
  if (tok) headers.set('X-UtilsHub-Token', tok);
  const resp = await fetch(url, { method: 'POST', headers, body: formData });
  const data = await resp.json();
  if (!resp.ok || data?.ok === false) {
    const err = new Error(data?.error || `Upload failed (${resp.status})`);
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

export function triggerDownload(downloadUrl, filename = '') {
  if (!downloadUrl) return;
  const a = document.createElement('a');
  a.href = tokenUrl(downloadUrl);
  if (filename) a.download = filename;
  a.style.display = 'none';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

export async function copyText(text) {
  const str = String(text ?? '');
  if (!str) return false;
  if (navigator.clipboard && window.isSecureContext !== false) {
    try {
      await navigator.clipboard.writeText(str);
      return true;
    } catch {
      // fall back below
    }
  }
  const ta = document.createElement('textarea');
  ta.value = str;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand('copy');
    return true;
  } finally {
    ta.remove();
  }
}

export function openExternalUrl(url) {
  if (!url) return;
  window.open(url, '_blank', 'noopener');
}

export function openPopupWindow(relUrl, name = 'utilshub_popup', width = 1360, height = 880) {
  if (!relUrl) return null;
  const w = Math.min(width, window.screen?.availWidth ? window.screen.availWidth - 40 : width);
  const h = Math.min(height, window.screen?.availHeight ? window.screen.availHeight - 60 : height);
  const left = Math.max(0, Math.round((window.screenX || 0) + ((window.outerWidth || w) - w) / 2));
  const top = Math.max(0, Math.round((window.screenY || 0) + ((window.outerHeight || h) - h) / 2));
  const features = `popup=yes,width=${w},height=${h},left=${left},top=${top},resizable=yes,scrollbars=yes`;
  const win = window.open(relUrl, name, features);
  if (win && typeof win.focus === 'function') win.focus();
  return win;
}
