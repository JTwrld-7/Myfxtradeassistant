(() => {
  const root = document.documentElement;
  const key = 'myfx-theme';

  function applyTheme(value) {
    const dark = value === 'dark';
    root.dataset.theme = dark ? 'dark' : 'light';
    for (const button of document.querySelectorAll('[data-theme-toggle]')) {
      button.setAttribute('aria-pressed', String(dark));
      button.querySelector('[data-theme-icon]').textContent = dark ? '\u263e' : '\u2600';
      button.querySelector('.theme-label').textContent = dark ? 'Dark' : 'Light';
    }
    window.dispatchEvent(new Event('myfx-theme-change'));
  }

  try {
    applyTheme(localStorage.getItem(key));
  } catch {
    applyTheme('light');
  }

  document.addEventListener('DOMContentLoaded', () => {
    applyTheme(root.dataset.theme);
    for (const button of document.querySelectorAll('[data-theme-toggle]')) {
      button.addEventListener('click', () => {
        const next = root.dataset.theme === 'dark' ? 'light' : 'dark';
        applyTheme(next);
        try { localStorage.setItem(key, next); } catch {}
      });
    }
  });

  window.addEventListener('storage', (event) => {
    if (event.key === key) applyTheme(event.newValue);
  });
})();
