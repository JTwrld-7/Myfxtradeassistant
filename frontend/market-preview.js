(() => {
  const canvas = document.getElementById('previewCanvas');
  const ctx = canvas.getContext('2d');
  const pair = document.getElementById('previewPair');
  const interval = document.getElementById('previewInterval');
  const refresh = document.getElementById('refreshPreview');
  const price = document.getElementById('previewPrice');
  const status = document.getElementById('previewStatus');
  const readout = document.getElementById('previewReadout');
  const money = new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD' });
  const time = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  let candles = [];
  let selected = null;
  let request;
  let plot;

  function draw() {
    const { clientWidth: width, clientHeight: height } = canvas;
    if (!width || !height) return;
    const scale = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    const theme = getComputedStyle(canvas);
    const color = (name) => theme.getPropertyValue(name).trim();
    ctx.fillStyle = color('--panel');
    ctx.fillRect(0, 0, width, height);
    if (!candles.length) {
      plot = null;
      readout.textContent = '';
      return;
    }

    const left = 8;
    const right = width - 68;
    const top = 8;
    const bottom = height - 10;
    const low = Math.min(...candles.map((bar) => bar.low));
    const high = Math.max(...candles.map((bar) => bar.high));
    const padding = Math.max((high - low) * .08, .01);
    const y = (value) => bottom - (value - low + padding) / (high - low + padding * 2) * (bottom - top);
    const slot = (right - left) / candles.length;
    plot = { left, slot };

    ctx.font = '10px "Segoe UI", sans-serif';
    ctx.textAlign = 'right';
    for (let i = 0; i <= 4; i++) {
      const value = low - padding + (high - low + padding * 2) * i / 4;
      const height = y(value);
      ctx.strokeStyle = color('--chart-grid');
      ctx.beginPath();
      ctx.moveTo(left, height);
      ctx.lineTo(right, height);
      ctx.stroke();
      ctx.fillStyle = color('--muted');
      ctx.fillText(money.format(value), width - 4, height + 3, 60);
    }
    candles.forEach((bar, index) => {
      const x = left + (index + .5) * slot;
      const ink = color(bar.close >= bar.open ? '--green' : '--red');
      const body = Math.max(1, slot * .62);
      ctx.strokeStyle = ink;
      ctx.beginPath();
      ctx.moveTo(x, y(bar.low));
      ctx.lineTo(x, y(bar.high));
      ctx.stroke();
      ctx.fillStyle = ink;
      ctx.fillRect(x - body / 2, Math.min(y(bar.open), y(bar.close)), body, Math.max(1, Math.abs(y(bar.close) - y(bar.open))));
    });
    const inspected = candles[Math.min(selected ?? candles.length - 1, candles.length - 1)];
    if (selected !== null) {
      const x = left + (candles.indexOf(inspected) + .5) * slot;
      ctx.strokeStyle = color('--crosshair');
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(x, top);
      ctx.lineTo(x, bottom);
      ctx.stroke();
      ctx.setLineDash([]);
    }
    readout.textContent = [
      time.format(new Date(inspected.time)),
      'O ' + money.format(inspected.open),
      'H ' + money.format(inspected.high),
      'L ' + money.format(inspected.low),
      'C ' + money.format(inspected.close),
    ].join(' \u00b7 ');
  }

  async function load() {
    if (request) return;
    const controller = new AbortController();
    request = controller;
    const finish = MyfxRefresh.start('refreshPreview');
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const params = new URLSearchParams({ symbol: pair.value, timeframe: interval.value });
      const response = await fetch('/api/v1/market-preview?' + params, {
        signal: controller.signal, credentials: 'omit',
      });
      if (!response.ok) throw new Error('Exchange feed unavailable');
      const data = await response.json();
      if (request !== controller) return;
      if (!data.candles?.length) throw new Error('No candles received');
      candles = data.candles;
      price.textContent = money.format(data.last_price ?? candles.at(-1).close);
      const quote = Date.parse(data.quote_at);
      const recent = Number.isFinite(quote) && Date.now() - quote < 60000;
      status.dataset.error = String(!recent);
      status.textContent = recent ? 'Auto-refreshes every 15 seconds'
        : Number.isFinite(quote) ? 'Last trade ' + time.format(quote) : 'Last available candles';
      draw();
    } catch {
      if (request !== controller) return;
      status.dataset.error = 'true';
      status.textContent = candles.length ? 'Feed unavailable. Showing the last received prices.'
        : 'Exchange prices unavailable. Select refresh to try again.';
    } finally {
      clearTimeout(timeout);
      if (request === controller) request = null;
      finish();
    }
  }

  function changeSelection() {
    request?.abort();
    request = null;
    candles = [];
    selected = null;
    price.textContent = '\u2014';
    status.dataset.error = 'false';
    status.textContent = 'Loading exchange prices\u2026';
    draw();
    load();
  }

  canvas.addEventListener('pointermove', (event) => {
    if (!plot) return;
    selected = Math.max(0, Math.min(candles.length - 1, Math.floor((event.offsetX - plot.left) / plot.slot)));
    draw();
  });
  canvas.addEventListener('pointerdown', (event) => {
    if (!plot || event.pointerType === 'mouse') return;
    selected = Math.max(0, Math.min(candles.length - 1, Math.floor((event.offsetX - plot.left) / plot.slot)));
    draw();
  });
  canvas.addEventListener('pointerleave', (event) => {
    if (event.pointerType === 'touch') return;
    selected = null;
    draw();
  });
  canvas.addEventListener('keydown', (event) => {
    if (!candles.length || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    const step = event.key === 'ArrowLeft' ? -1 : 1;
    selected = Math.max(0, Math.min(candles.length - 1, (selected ?? candles.length - 1) + step));
    draw();
  });
  pair.addEventListener('change', changeSelection);
  interval.addEventListener('change', changeSelection);
  refresh.addEventListener('click', load);
  window.addEventListener('myfx-theme-change', draw);
  new ResizeObserver(draw).observe(canvas);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
  setInterval(() => { if (!document.hidden) load(); }, 15000);
  load();
})();
