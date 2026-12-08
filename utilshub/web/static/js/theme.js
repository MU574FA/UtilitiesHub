// Pure CSS custom property theme engine synchronized with /api/theme/palette.

export function applyPalette(palette) {
  if (!palette || typeof palette !== 'object') return;
  const root = document.documentElement;
  root.setAttribute('data-theme', palette.dark ? 'dark' : 'light');

  const map = {
    '--bg': palette.bg,
    '--surface': palette.surface,
    '--surface2': palette.surface2,
    '--fg': palette.fg,
    '--muted': palette.muted,
    '--line': palette.line,
    '--input': palette.input,
    '--ok': palette.ok,
    '--warn': palette.warn,
    '--err': palette.err,
    '--info': palette.info,
    '--accent': palette.accent,
    '--accent-fg': palette.accent_fg,
    '--accent-soft': palette.accent_soft,
    '--accent-hover': palette.accent_hover,
    '--sel-fg': palette.sel_fg,
    '--canvas': palette.canvas,
    '--hover': palette.hover,
  };
  for (const [k, v] of Object.entries(map)) {
    if (v) root.style.setProperty(k, String(v));
  }
  if (palette.pad !== undefined) root.style.setProperty('--pad', `${palette.pad}px`);
  if (palette.row_height !== undefined) root.style.setProperty('--row-h', `${palette.row_height}px`);
  if (palette.font_size !== undefined) {
    const scale = Number(palette.scale || 1) || 1;
    const px = Math.round((Number(palette.font_size || 10) + 3) * scale);
    root.style.setProperty('--font-size', `${Math.max(11, Math.min(22, px))}px`);
  }
  if (palette.font_family) {
    root.style.setProperty('--font-family', `"${palette.font_family}", system-ui, -apple-system, sans-serif`);
  }
}
