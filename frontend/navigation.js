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
