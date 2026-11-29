const siteHeader = document.querySelector('.site-header');
const menuToggle = siteHeader?.querySelector('.nav-toggle');

if (menuToggle) {
  const closeMenu = () => menuToggle.setAttribute('aria-expanded', 'false');
  menuToggle.addEventListener('click', () => {
    menuToggle.setAttribute('aria-expanded', String(menuToggle.getAttribute('aria-expanded') === 'false'));
  });

  document.addEventListener('click', (event) => {
    if (!siteHeader.contains(event.target)) closeMenu();
  });

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && menuToggle.getAttribute('aria-expanded') === 'true') {
      closeMenu();
      menuToggle.focus();
    }
  });

  window.matchMedia('(max-width: 1050px)').addEventListener('change', closeMenu);
  siteHeader.dataset.menuReady = 'true';
}

if (siteHeader) {
  const shortcuts = [
    ['dashboard.html', 'Dashboard', '\u25a6'],
    ['market.html', 'Markets', '\u2197'],
    ['signals.html', 'Signals', '\u21c4'],
    ['notifications.html', 'Alerts', '\u25c6'],
    ['settings.html', 'Settings', '\u2699']
  ];
  const tabs = document.createElement('nav');
  const page = location.pathname.split('/').pop();
  tabs.className = 'mobile-tabs';
  tabs.setAttribute('aria-label', 'Phone navigation');
  for (const [target, label, glyph] of shortcuts) {
    const link = document.createElement('a');
    link.className = 'mobile-tab';
    link.href = target;
    if (target === page) link.setAttribute('aria-current', 'page');

    const icon = document.createElement('span');
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = glyph;
    const text = document.createElement('span');
    text.textContent = label;
    link.append(icon, text);
    tabs.append(link);
  }
  siteHeader.closest('.app-shell').append(tabs);
}
