(function () {
  const publicPages = new Set(['index.html', 'signin.html']);
  const page = window.location.pathname.split('/').pop() || 'index.html';
  const apiBase = () => {
    if (window.location.protocol === 'file:') return 'http://127.0.0.1:8000';
    return window.location.origin;
  };
  const token = () => sessionStorage.getItem('myfx_auth_token') || '';

  function errorMessage(detail, fallback) {
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) {
      return detail.map((item) => {
        const field = Array.isArray(item.loc) ? item.loc.slice(1).join('.') : '';
        const message = item.msg || 'Invalid value';
        if (field === 'username' && item.type === 'string_pattern_mismatch') {
          return 'Username may contain letters, numbers, spaces, dots, underscores or hyphens.';
        }
        return field ? `${field}: ${message}` : message;
      }).join(' ');
    }
    return fallback;
  }

  async function api(path, options = {}) {
    const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) };
    if (token()) headers.Authorization = `Bearer ${token()}`;
    const response = await fetch((sessionStorage.getItem('myfx_api_url') || apiBase()) + path, { ...options, headers });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(errorMessage(body.detail, `Request failed (${response.status})`));
    return body;
  }

  const auth = {
    api,
    apiBase,
    token,
    user: null,
    isAdmin: () => Boolean(auth.user && auth.user.role === 'admin'),
    saveSession(apiUrl, session) {
      sessionStorage.setItem('myfx_api_url', apiUrl.replace(/\/+$/, ''));
      sessionStorage.setItem('myfx_auth_token', session.token);
    },
    clearSession() {
      sessionStorage.removeItem('myfx_auth_token');
    },
    async signOut() {
      try {
        if (token()) await api('/api/v1/auth/logout', { method: 'POST' });
      } finally {
        auth.clearSession();
        window.location.href = 'signin.html';
      }
    }
  };
  window.MyfxAuth = auth;

  if (!publicPages.has(page)) {
    document.documentElement.classList.add('auth-pending');
    document.addEventListener('DOMContentLoaded', async () => {
      try {
        if (window.location.origin === 'http://127.0.0.1:18765') {
          sessionStorage.removeItem('myfx_api_url');
          const response = await fetch('/api/v1/auth/local-recovery', {method: 'POST', headers: {'X-Local-Recovery': '1'}});
          const result = await response.json();
          if (!response.ok) throw new Error(result.detail || 'Recovery failed');
          auth.saveSession(window.location.origin, result);
        }
        if (!token()) throw new Error('Sign in required');
        auth.user = await api('/api/v1/auth/me');
        document.querySelectorAll('[data-user-name]').forEach((item) => {
          item.textContent = `${auth.user.username} · ${auth.user.role}`;
        });
        document.querySelectorAll('[data-admin-only]').forEach((item) => {
          item.hidden = !auth.isAdmin();
        });
        document.querySelectorAll('[data-sign-out]').forEach((button) => {
          button.addEventListener('click', () => auth.signOut());
        });
        document.documentElement.classList.remove('auth-pending');
        document.documentElement.classList.add('auth-ready');
        window.dispatchEvent(new CustomEvent('myfx-auth-ready'));
      } catch (error) {
        auth.clearSession();
        if (window.location.port === '18765') {
          document.documentElement.classList.remove('auth-pending');
          document.body.replaceChildren();
          const message = document.createElement('pre');
          message.textContent = 'RECOVERY BUILD 4: ' + error.message;
          document.body.append(message);
          return;
        }
        window.location.replace(`signin.html?next=${encodeURIComponent(page + window.location.hash)}`);
      }
    }, { once: true });
  }
})();
