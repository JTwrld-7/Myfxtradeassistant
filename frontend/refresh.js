(() => {
  const pending = new Map();

  window.MyfxRefresh = {
    start(id) {
      const button = document.getElementById(id);
      pending.set(id, (pending.get(id) || 0) + 1);
      button.setAttribute('aria-busy', 'true');
      return () => {
        const left = pending.get(id) - 1;
        if (left > 0) pending.set(id, left);
        else {
          pending.delete(id);
          button.setAttribute('aria-busy', 'false');
        }
      };
    }
  };
})();
