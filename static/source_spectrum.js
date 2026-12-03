const section = document.getElementById('spectrum-section');
const status = document.getElementById('spectrum-status');
const plot = document.getElementById('spectrum-plot');
const sourceId = section?.dataset.sourceId;
const componentColors = {
  0: '#00876c',
  1: '#2878b5',
  2: '#e3a018',
  3: '#d1495b'
};
const fallbackComponentColors = ['#00876c', '#2878b5', '#e3a018', '#d1495b'];

if (section && sourceId) {
  loadSpectrum(sourceId).catch(error => {
    status.classList.add('err');
    status.textContent = error.message;
  });
}

async function loadSpectrum(sourceId) {
  const response = await fetch('/api/spectrum/' + encodeURIComponent(sourceId), {
    cache: 'no-store'
  });
  const data = await response.json();
  if (!response.ok) {
    throw new Error(data.error || 'Spectrum request failed (' + response.status + ').');
  }

  const series = [
    { label: 'Observed flux', values: data.flux, color: '#364152' },
    { label: 'Total fit', values: data.model, color: '#7046a8' },
    { label: 'Additive continuum', values: data.additive_continuum, color: '#b65f20' },
    ...(data.components || []).map((component, index) => ({
      label: component.label || 'LOSVD ' + component.id,
      values: component.values,
      color: componentColors[component.id] ||
        fallbackComponentColors[index % fallbackComponentColors.length]
    }))
  ].filter(item => Array.isArray(item.values));
  if (!series.length || !Array.isArray(data.wave) || !data.wave.length) {
    throw new Error('The spectrum file contains no plottable data.');
  }

  plot.hidden = false;
  status.textContent = '';
  const legend = document.getElementById('spectrum-series');
  for (const item of series) {
    const label = document.createElement('label');
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.checked = true;
    checkbox.addEventListener('change', () => {
      item.visible = checkbox.checked;
      draw();
    });
    const swatch = document.createElement('span');
    Object.assign(swatch.style, {
      width: '10px',
      height: '10px',
      borderRadius: '50%',
      background: item.color
    });
    label.append(checkbox, swatch, document.createTextNode(item.label));
    legend.append(label);
    item.visible = true;
  }

  const canvas = document.getElementById('spectrum-chart');
  const context = canvas.getContext('2d');
  if (!context) throw new Error('This browser could not initialize the spectrum plot.');

  const wave = data.wave.map(value => value === null ? null : Number(value));
  const observedButton = document.getElementById('spectrum-observed');
  const restButton = document.getElementById('spectrum-rest');
  const hasRedshift = data.z !== null && data.z !== undefined &&
    Number.isFinite(Number(data.z)) && Number(data.z) > -1;
  restButton.disabled = !hasRedshift;
  if (!hasRedshift) restButton.title = 'A valid redshift is not available for this spectrum.';

  let restFrame = false;
  let xMin = 0;
  let xMax = 1;
  let plotBounds = null;
  let dragStart = null;
  const wavelengthScale = () => restFrame ? 1 / (1 + Number(data.z)) : 1;
  const visibleWavelengths = () => wave
    .filter(Number.isFinite)
    .map(value => value * wavelengthScale());

  function draw() {
    const rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const pixelRatio = window.devicePixelRatio || 1;
    canvas.width = Math.round(rect.width * pixelRatio);
    canvas.height = Math.round(rect.height * pixelRatio);
    context.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
    context.clearRect(0, 0, rect.width, rect.height);

    const margin = { left: 62, right: 12, top: 12, bottom: 38 };
    const width = rect.width - margin.left - margin.right;
    const height = rect.height - margin.top - margin.bottom;
    const visible = series.filter(item => item.visible);
    let yMin = Infinity;
    let yMax = -Infinity;
    for (const item of visible) {
      const count = Math.min(wave.length, item.values.length);
      for (let index = 0; index < count; index++) {
        const x = wave[index] === null ? NaN : wave[index] * wavelengthScale();
        const y = item.values[index] === null ? NaN : Number(item.values[index]);
        if (x >= xMin && x <= xMax && Number.isFinite(y)) {
          yMin = Math.min(yMin, y);
          yMax = Math.max(yMax, y);
        }
      }
    }
    if (!Number.isFinite(yMin) || !Number.isFinite(yMax)) {
      status.textContent = 'No finite values are visible in the selected wavelength range.';
      return;
    }
    status.textContent = '';
    if (yMin === yMax) { yMin -= 1; yMax += 1; }
    const padding = (yMax - yMin) * 0.08;
    yMin -= padding;
    yMax += padding;
    plotBounds = { left: margin.left, width };
    const xPixel = value => margin.left + (value - xMin) / (xMax - xMin) * width;
    const yPixel = value => margin.top + (yMax - value) / (yMax - yMin) * height;

    context.font = '12px system-ui, sans-serif';
    context.strokeStyle = '#e5deed';
    context.fillStyle = '#70647d';
    context.lineWidth = 1;
    for (let tick = 0; tick <= 4; tick++) {
      const x = xMin + (xMax - xMin) * tick / 4;
      const y = yMin + (yMax - yMin) * tick / 4;
      const xPoint = xPixel(x);
      const yPoint = yPixel(y);
      context.beginPath();
      context.moveTo(xPoint, margin.top);
      context.lineTo(xPoint, margin.top + height);
      context.stroke();
      context.beginPath();
      context.moveTo(margin.left, yPoint);
      context.lineTo(margin.left + width, yPoint);
      context.stroke();
      context.textAlign = 'center';
      context.fillText(x.toFixed(xMax - xMin < 10 ? 2 : 0), xPoint, rect.height - 14);
      context.textAlign = 'right';
      context.fillText(y.toPrecision(4), margin.left - 8, yPoint + 4);
    }
    context.save();
    context.translate(16, margin.top + height / 2);
    context.rotate(-Math.PI / 2);
    context.textAlign = 'center';
    context.fillText('Flux', 0, 0);
    context.restore();
    context.textAlign = 'center';
    context.fillText(
      restFrame ? 'Rest wavelength (Å)' : 'Observed wavelength (Å)',
      margin.left + width / 2,
      rect.height - 2
    );

    for (const item of visible) {
      context.beginPath();
      context.strokeStyle = item.color;
      context.lineWidth = item.label === 'Observed flux' ? 1 : 1.5;
      let drawing = false;
      const count = Math.min(wave.length, item.values.length);
      for (let index = 0; index < count; index++) {
        const x = wave[index] === null ? NaN : wave[index] * wavelengthScale();
        const y = item.values[index] === null ? NaN : Number(item.values[index]);
        if (!Number.isFinite(x) || !Number.isFinite(y) || x < xMin || x > xMax) {
          drawing = false;
          continue;
        }
        if (drawing) context.lineTo(xPixel(x), yPixel(y));
        else { context.moveTo(xPixel(x), yPixel(y)); drawing = true; }
      }
      context.stroke();
    }
  }

  function resetRange() {
    const values = visibleWavelengths();
    if (!values.length) {
      throw new Error('The spectrum has no finite wavelength values.');
    }
    xMin = Math.min(...values);
    xMax = Math.max(...values);
    if (xMin === xMax) { xMin -= 0.5; xMax += 0.5; }
    draw();
  }

  function zoom(factor, anchor = (xMin + xMax) / 2) {
    xMin = anchor - (anchor - xMin) * factor;
    xMax = anchor + (xMax - anchor) * factor;
    draw();
  }

  observedButton.addEventListener('click', () => {
    restFrame = false;
    observedButton.setAttribute('aria-pressed', 'true');
    restButton.setAttribute('aria-pressed', 'false');
    resetRange();
  });
  restButton.addEventListener('click', () => {
    if (!hasRedshift) return;
    restFrame = true;
    observedButton.setAttribute('aria-pressed', 'false');
    restButton.setAttribute('aria-pressed', 'true');
    resetRange();
  });
  document.getElementById('spectrum-zoom-in').addEventListener('click', () => zoom(0.7));
  document.getElementById('spectrum-zoom-out').addEventListener('click', () => zoom(1.4));
  document.getElementById('spectrum-reset').addEventListener('click', resetRange);
  canvas.addEventListener('wheel', event => {
    event.preventDefault();
    const x = event.clientX - canvas.getBoundingClientRect().left;
    const anchor = xMin + (x - (plotBounds?.left || 62)) /
      (plotBounds?.width || 1) * (xMax - xMin);
    zoom(event.deltaY < 0 ? 0.8 : 1.25, Math.min(xMax, Math.max(xMin, anchor)));
  }, { passive: false });
  canvas.addEventListener('pointerdown', event => {
    dragStart = { x: event.clientX, min: xMin, max: xMax };
    canvas.setPointerCapture(event.pointerId);
  });
  canvas.addEventListener('pointermove', event => {
    if (!dragStart || !plotBounds) return;
    const shift = (event.clientX - dragStart.x) / plotBounds.width *
      (dragStart.max - dragStart.min);
    xMin = dragStart.min - shift;
    xMax = dragStart.max - shift;
    draw();
  });
  canvas.addEventListener('pointerup', () => { dragStart = null; });
  canvas.addEventListener('pointercancel', () => { dragStart = null; });
  new ResizeObserver(draw).observe(canvas);
  resetRange();
}
