/* Apply before paint. The copy has its own origin and preferences. */
(() => {
  let theme;
  try { theme = localStorage.getItem('litpilot.theme'); } catch {}
  document.documentElement.dataset.theme = ['light', 'dark'].includes(theme)
    ? theme : (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
})();
