const byId = id => document.getElementById(id);

async function fetchJson(url, options) {
  const response = await fetch(url, options);
  if (response.status === 401) {
    const next = location.pathname + location.search;
    location.replace('/login.html?next=' + encodeURIComponent(next));
    throw new Error('Session expired. Sign in again.');
  }
  let data = null;
  try {
    data = await response.json();
  } catch (_) {
    data = null;
  }
  if (!response.ok) throw new Error((data && (data.error || data.message)) || `Request failed (${response.status})`);
  return data;
}
const number = new Intl.NumberFormat(undefined, {maximumFractionDigits: 2});
const providerMeta = new Map();
let financialYears = [];
let currentData = null;
let currentCurrency = 'USD';
let lookupVersion = 0;
let pendingCache = null;
let lastSubmitButton = null;

function formatCurrency(value, currency, compact) {
  if (value == null || !Number.isFinite(value)) return '—';
  const code = currency || 'USD';
  const options = {
    style: 'currency',
    currency: code,
    maximumFractionDigits: compact ? 2 : 2,
  };
  if (compact) options.notation = 'compact';
  try {
    return new Intl.NumberFormat(undefined, options).format(value);
  } catch {
    return new Intl.NumberFormat(undefined, {
      style: 'currency',
      currency: 'USD',
      notation: compact ? 'compact' : 'standard',
      maximumFractionDigits: 2,
    }).format(value);
  }
}

function formatUpdated(value) {
  if (!value) return 'unknown';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString();
}

function formatChartValue(value, format, currency, axis) {
  if (value == null || !Number.isFinite(value)) return '—';
  if (format === 'currency') return formatCurrency(value, currency, true);
  if (format === 'currency_share') return formatCurrency(value, currency, false);
  if (format === 'ratio') return `${number.format(value)}×`;
  return `${number.format(value)}%`;
}

function drawChart(id, labels, datasets, options = {}) {
  const canvas = byId(id);
  if (!canvas) return;
  Chart.getChart(canvas)?.destroy();
  const {
    type = 'bar',
    format = 'percent',
    currency = 'USD',
    legend = datasets.length > 1,
  } = options;
  const axis = value => formatChartValue(value, format, currency, true);
  const tip = value => formatChartValue(value, format, currency, false);
  new Chart(canvas, {
    type,
    data: {labels, datasets},
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: {mode: 'index', intersect: false},
      plugins: {
        legend: {
          display: legend,
          position: 'bottom',
          labels: {boxWidth: 10, usePointStyle: true, padding: 12},
        },
        tooltip: {
          callbacks: {
            label(context) {
              const value = context.parsed.y;
              if (value == null || !Number.isFinite(value)) return `${context.dataset.label}: —`;
              return `${context.dataset.label}: ${tip(value)}`;
            },
          },
        },
      },
      scales: {
        x: {
          grid: {display: false},
          ticks: {maxRotation: 45, minRotation: 0, autoSkip: true, maxTicksLimit: 14},
        },
        y: {
          beginAtZero: type === 'bar' || format === 'percent' || format === 'ratio',
          grid: {color: '#eef2f7'},
          ticks: {callback: value => axis(value)},
        },
      },
    },
  });
}

const metrics = [
  ['Revenue growth', 'revenue_growth', '%', 'above 10%', v => v > 10, 'cagr'],
  ['FCF growth', 'fcf_growth', '%', 'above 10%', v => v > 10, 'cagr'],
  ['Super ROIC', 'roic', '%', 'above 15%', v => v > 15, 'average'],
  ['Net debt / FCF', 'net_debt_fcf', '×', 'below 3×', v => v < 3, 'latest'],
  ['Share count change', 'share_change', '%', 'at or below 0%', v => v <= 0, 'total'],
  ['FCF margin', 'margin', '%', 'above 10%', v => v > 10, 'average'],
];

function renderTiles(data) {
  const container = byId('stockTiles');
  container.replaceChildren();
  const summary = data.summary || {};
  const years = data.summary_years || {};
  for (const [label, key, unit, target, meetsTarget, kind] of metrics) {
    const value = summary[key];
    const hasValue = value != null && Number.isFinite(value);
    const span = years[key];
    let period;
    if (kind === 'latest') period = 'Latest fiscal year';
    else if (kind === 'total') period = span ? `${span}-year total change` : '5-year total change';
    else if (kind === 'average') period = span ? `${span}-year average` : '5-year average';
    else period = span ? `${span}-year CAGR` : '5-year CAGR';
    const pass = hasValue && meetsTarget(value);
    const tile = document.createElement('article');
    tile.className = 'quality-tile ' + (hasValue ? (pass ? 'meets' : 'misses') : 'na');
    const title = document.createElement('h3');
    const icon = document.createElement('span');
    icon.className = 'quality-icon';
    icon.textContent = hasValue ? (pass ? '✓' : '×') : '–';
    title.append(icon, document.createTextNode(label));
    const strong = document.createElement('strong');
    strong.className = 'quality-value';
    strong.textContent = hasValue ? `${number.format(value)}${unit}` : '—';
    const note = document.createElement('span');
    note.className = 'quality-note';
    note.textContent = hasValue
      ? `${pass ? 'Meets' : 'Misses'} criterion (${target}) · ${period}`
      : `Not scored · ${target}`;
    tile.append(title, strong, note);
    container.append(tile);
  }
}

function renderTable(data) {
  const table = byId('metrics');
  table.replaceChildren();
  const head = table.createTHead().insertRow();
  for (const title of ['Indicator', 'Summary', ...(data.years || []).map(year => year.end)]) {
    const cell = document.createElement('th');
    cell.textContent = title;
    head.append(cell);
  }
  const body = table.createTBody();
  for (const [label, key, unit] of metrics) {
    const row = body.insertRow();
    const title = document.createElement('th');
    title.textContent = label;
    row.append(title);
    for (const source of [data.summary || {}, ...(data.years || [])]) {
      const cell = row.insertCell();
      cell.className = 'num';
      const value = source[key];
      cell.textContent = value == null || !Number.isFinite(value) ? '—' : `${number.format(value)}${unit}`;
    }
  }
}

function renderCagrs(id, cagrs) {
  const container = byId(id);
  container.replaceChildren();
  let shown = 0;
  for (const [label, key] of [['5Y', '5'], ['10Y', '10'], ['20Y', '20']]) {
    const value = cagrs?.[key];
    if (value == null || !Number.isFinite(value)) continue;
    const badge = document.createElement('span');
    badge.className = 'cagr-badge' + (value < 0 ? ' neg' : '');
    badge.textContent = `${label}: ${number.format(value)}%`;
    container.append(badge);
    shown++;
  }
  if (!shown) {
    const badge = document.createElement('span');
    badge.className = 'cagr-badge';
    badge.textContent = 'Insufficient history';
    container.append(badge);
  }
}

function renderCharts() {
  if (!currentData) return;
  const history = currentData.history || [];
  const windowSize = Number(byId('chartWindow').value) || 0;
  const rows = windowSize > 0 ? history.slice(-windowSize) : history;
  const labels = rows.map(row => row.end.slice(0, 4));
  const currency = currentData.currency || 'USD';

  drawChart('revenueChart', labels, [{
    label: 'Revenue',
    data: rows.map(row => row.revenue),
    backgroundColor: '#3b82f6',
    borderRadius: 4,
  }], {format: 'currency', currency});

  const hasSbc = rows.some(row => row.sbc != null);
  const fcfDatasets = [{
    label: 'Free cash flow',
    data: rows.map(row => row.fcf),
    backgroundColor: '#3b82f6',
    borderRadius: 4,
  }];
  if (hasSbc) {
    fcfDatasets.push({
      label: 'SBC',
      data: rows.map(row => row.sbc),
      backgroundColor: '#f59e0b',
      borderRadius: 4,
    });
  }
  drawChart('fcfChart', labels, fcfDatasets, {format: 'currency', currency});

  drawChart('fcfPerShareChart', labels, [{
    label: 'FCF per share',
    data: rows.map(row => row.fcf_per_share),
    backgroundColor: '#3b82f6',
    borderRadius: 4,
  }], {format: 'currency_share', currency});

  drawChart('roicChart', labels, [
    {
      label: 'Super ROIC',
      data: rows.map(row => row.roic),
      borderColor: '#4f46e5',
      backgroundColor: 'rgba(79, 70, 229, .12)',
      fill: true,
      tension: .25,
      pointRadius: 3,
      spanGaps: true,
    },
    {
      label: 'Target 15%',
      data: labels.map(() => 15),
      borderColor: '#94a3b8',
      borderDash: [6, 4],
      borderWidth: 1.5,
      pointRadius: 0,
      fill: false,
    },
  ], {type: 'line', format: 'percent', currency});

  drawChart('netDebtFcfChart', labels, [
    {
      type: 'bar',
      label: 'Net debt / FCF',
      data: rows.map(row => row.net_debt_fcf),
      backgroundColor: '#0ea5e9',
      borderRadius: 4,
    },
    {
      type: 'line',
      label: 'Target 3×',
      data: labels.map(() => 3),
      borderColor: '#94a3b8',
      borderDash: [6, 4],
      borderWidth: 1.5,
      pointRadius: 0,
      fill: false,
    },
  ], {type: 'bar', format: 'ratio', currency});

  const changeColors = rows.map(row => {
    if (row.share_change == null) return '#cbd5e1';
    return row.share_change > 0 ? '#dc2626' : '#059669';
  });
  drawChart('shareChangeChart', labels, [
    {
      type: 'bar',
      label: 'Share count change (YoY)',
      data: rows.map(row => row.share_change),
      backgroundColor: changeColors,
      borderRadius: 4,
    },
    {
      type: 'line',
      label: 'Target 0%',
      data: labels.map(() => 0),
      borderColor: '#94a3b8',
      borderDash: [6, 4],
      borderWidth: 1.5,
      pointRadius: 0,
      fill: false,
    },
  ], {type: 'bar', format: 'percent', currency});

  drawChart('fcfMarginChart', labels, [
    {
      label: 'FCF margin',
      data: rows.map(row => row.margin),
      borderColor: '#059669',
      backgroundColor: 'rgba(5, 150, 105, .12)',
      fill: true,
      tension: .25,
      pointRadius: 3,
      spanGaps: true,
    },
    {
      label: 'Target 10%',
      data: labels.map(() => 10),
      borderColor: '#94a3b8',
      borderDash: [6, 4],
      borderWidth: 1.5,
      pointRadius: 0,
      fill: false,
    },
  ], {type: 'line', format: 'percent', currency});

  drawChart('grossMarginChart', labels, [{
    label: 'Gross margin',
    data: rows.map(row => row.gross_margin),
    borderColor: '#7c3aed',
    backgroundColor: 'rgba(124, 58, 237, .12)',
    fill: true,
    tension: .25,
    pointRadius: 3,
    spanGaps: true,
  }], {type: 'line', format: 'percent', currency, legend: false});
}

function providerLabel(id) {
  return providerMeta.get(id)?.label || id || '—';
}

function updateProviderNote() {
  const provider = providerMeta.get(byId('provider').value);
  if (!provider) return;
  let note = `${provider.coverage} · ${provider.history}. ${provider.note}`;
  if (provider.requires_key && !provider.configured) {
    note = `Set ${provider.env} in the environment, then restart Folio. ${note}`;
  }
  byId('providerNote').textContent = note;
}

async function loadProviders() {
  const select = byId('provider');
  try {
    const data = await fetchJson('/api/stock/providers');
    select.replaceChildren();
    for (const provider of data.providers || []) {
      providerMeta.set(provider.id, provider);
      const option = document.createElement('option');
      option.value = provider.id;
      const status = provider.requires_key
        ? (provider.configured ? 'key ready' : 'API key required')
        : 'no key';
      option.textContent = `${provider.label} (${status})`;
      if (provider.requires_key && !provider.configured) option.disabled = true;
      if (provider.id === data.default) option.selected = true;
      select.append(option);
    }
    select.onchange = updateProviderNote;
    updateProviderNote();
  } catch (error) {
    byId('providerNote').textContent = error.message;
    const option = document.createElement('option');
    option.value = 'sec';
    option.textContent = 'SEC EDGAR';
    select.append(option);
  }
}

function render(data) {
  currentData = data;
  currentCurrency = data.currency || 'USD';
  financialYears = Array.isArray(data.history) && data.history.length ? data.history : data.years;
  byId('company').textContent = data.name || data.ticker || '—';
  const meta = [data.ticker, providerLabel(data.source), data.currency];
  if (data.updated_at) meta.push(`Updated ${formatUpdated(data.updated_at)}`);
  byId('companyMeta').textContent = meta.filter(Boolean).join(' · ');
  const latest = (data.years || []).at(-1);
  byId('latestYear').textContent = latest ? latest.end : '—';
  byId('currency').textContent = data.currency || '—';
  const pill = byId('sourcePill');
  pill.hidden = false;
  pill.textContent = providerLabel(data.source);

  const warnings = byId('warnings');
  warnings.replaceChildren();
  for (const message of data.warnings || []) {
    const item = document.createElement('div');
    item.className = 'warning';
    item.textContent = message;
    warnings.append(item);
  }

  renderTiles(data);
  renderTable(data);
  renderCagrs('cagrRevenue', data.cagrs?.revenue);
  renderCagrs('cagrFcf', data.cagrs?.fcf);
  renderCagrs('cagrFcfPerShare', data.cagrs?.fcf_per_share);
  byId('results').hidden = false;
  renderCharts();
  updateProjection();
}

async function loadPE(ticker, provider, version) {
  const status = byId('peStatus');
  status.textContent = 'Loading historical prices…';
  byId('pePlot').hidden = true;
  Chart.getChart(byId('peChart'))?.destroy();
  try {
    const years = await fetchJson(
      `/api/stock-pe?ticker=${encodeURIComponent(ticker)}&provider=${encodeURIComponent(provider)}`
    );
    if (version !== lookupVersion) return;
    if (!Array.isArray(years)) throw new Error('No P/E history available');
    if (!years.some(year => year.pe != null)) {
      status.textContent = 'No comparable prices and positive diluted earnings available.';
      return;
    }
    const latest = years.filter(year => year.pe != null).at(-1);
    status.textContent = `Latest available: ${number.format(latest.pe)}× · Fiscal year ended ${latest.end}`;
    byId('pePlot').hidden = false;
    drawChart('peChart', years.map(year => year.end), [{
      label: 'Annual P/E',
      data: years.map(year => year.pe),
      borderColor: '#4f46e5',
      backgroundColor: 'rgba(79, 70, 229, .1)',
      tension: .2,
      pointRadius: 4,
      spanGaps: true,
    }], {type: 'line', format: 'ratio', currency: currentCurrency, legend: false});
  } catch (error) {
    if (version === lookupVersion) status.textContent = error.message;
  }
}

function hideCachePrompt() {
  byId('cachePrompt').hidden = true;
  byId('cacheUpdated').textContent = '';
}

function showCachePrompt(entry) {
  const {data, ticker, provider} = entry;
  byId('cacheUpdated').textContent =
    `Last updated ${formatUpdated(data.updated_at)} for ${data.ticker || ticker} from ${providerLabel(provider)}.`;
  byId('cachePrompt').hidden = false;
}

function setSubmitBusy(busy, button = lastSubmitButton) {
  if (button) button.disabled = busy;
}

async function requestAnalysis(ticker, provider, refresh = false) {
  const params = new URLSearchParams({ticker, provider});
  if (refresh) params.set('refresh', '1');
  return fetchJson(`/api/stock-analysis?${params.toString()}`);
}

function showRendered(data, ticker, provider, version, message) {
  render(data);
  byId('status').textContent = message || '';
  loadPE(data.ticker || ticker, provider, version);
}

byId('useCachedBtn').onclick = () => {
  if (!pendingCache) return;
  const entry = pendingCache;
  if (entry.version !== lookupVersion) return;
  pendingCache = null;
  hideCachePrompt();
  showRendered(
    entry.data, entry.ticker, entry.provider, entry.version,
    `Showing cached data from ${formatUpdated(entry.data.updated_at)}`
  );
};

byId('updateDataBtn').onclick = async () => {
  if (!pendingCache) return;
  const entry = pendingCache;
  if (entry.version !== lookupVersion) return;
  hideCachePrompt();
  const button = byId('updateDataBtn');
  const useButton = byId('useCachedBtn');
  button.disabled = true;
  useButton.disabled = true;
  setSubmitBusy(true);
  byId('status').textContent = 'Updating from data source…';
  try {
    const data = await requestAnalysis(entry.ticker, entry.provider, true);
    if (entry.version !== lookupVersion) return;
    pendingCache = null;
    showRendered(data, entry.ticker, entry.provider, entry.version, '');
  } catch (error) {
    if (entry.version === lookupVersion) {
      byId('status').textContent = error.message;
      pendingCache = entry;
      showCachePrompt(entry);
    }
  } finally {
    button.disabled = false;
    useButton.disabled = false;
    if (entry.version === lookupVersion) setSubmitBusy(false);
  }
};

byId('lookup').onsubmit = async event => {
  event.preventDefault();
  const button = event.target.querySelector('button[type="submit"]') || event.target.querySelector('button');
  lastSubmitButton = button;
  const ticker = byId('ticker').value.trim();
  const provider = byId('provider').value || 'sec';
  button.disabled = true;
  const version = ++lookupVersion;
  pendingCache = null;
  hideCachePrompt();
  byId('status').textContent = 'Loading annual statements…';
  byId('results').hidden = true;
  byId('warnings').replaceChildren();
  try {
    const data = await requestAnalysis(ticker, provider);
    if (version !== lookupVersion) return;
    if (data.cached) {
      pendingCache = {data, ticker, provider, version};
      showCachePrompt(pendingCache);
      byId('status').textContent = '';
      return;
    }
    showRendered(data, ticker, provider, version, '');
  } catch (error) {
    if (version === lookupVersion) byId('status').textContent = error.message;
  } finally {
    if (version === lookupVersion) button.disabled = false;
  }
};

function updateProjection() {
  const output = byId('valuation');
  if (!financialYears.length) {
    output.value = '';
    return;
  }
  const windowSize = Number(byId('fcfWindow').value) || 10;
  const latest = financialYears.at(-1);
  const latestYear = Number((latest?.end || '').slice(0, 4));
  const selected = financialYears.filter(year =>
    latestYear - Number(year.end.slice(0, 4)) < windowSize
  ).slice(-windowSize);
  const reported = selected.filter(year => Number.isFinite(year.fcf));
  const hasHistory = reported.length > 0;
  byId('fcfCoverage').textContent = hasHistory
    ? `${reported.length} reported fiscal years (${reported[0].end} to ${reported.at(-1).end})`
    : '';
  byId('fcfPlot').hidden = !hasHistory;
  if (!hasHistory) {
    Chart.getChart(byId('projectionChart'))?.destroy();
    output.value = 'No annual free cash flow figures are available for this ticker.';
    return;
  }
  const growth = byId('growth').valueAsNumber / 100;
  const discount = byId('discount').valueAsNumber / 100;
  const terminal = byId('terminal').valueAsNumber / 100;
  const labels = selected.map(year => year.end);
  const history = selected.map(year => year.fcf == null ? null : year.fcf);
  const projected = Array(history.length - 1).fill(null);
  projected.push(history.at(-1));
  const base = [...financialYears].reverse().find(year =>
    Number.isFinite(year.fcf) && year.fcf > 0 && Number.isFinite(year.shares) && year.shares > 0
  );
  const validGrowth = Number.isFinite(growth) && growth > -1;
  let cash = base ? base.fcf : null;
  let value = 0;
  for (let year = 1; year <= 5; year++) {
    labels.push(`Forecast +${year}`);
    cash = validGrowth && Number.isFinite(cash) && cash > 0 ? cash * (1 + growth) : null;
    projected.push(Number.isFinite(cash) ? cash : null);
    if (Number.isFinite(cash)) value += cash / (1 + discount) ** year;
  }
  drawChart('projectionChart', labels, [
    {
      label: 'Reported FCF',
      data: history,
      borderColor: '#4f46e5',
      backgroundColor: 'rgba(79, 70, 229, .1)',
      tension: .2,
      pointRadius: 2,
    },
    {
      label: 'Projected FCF',
      data: projected,
      borderColor: '#059669',
      borderDash: [6, 4],
      tension: .2,
      pointRadius: 2,
    },
  ], {type: 'line', format: 'currency', currency: currentCurrency || 'USD'});
  if (!Number.isFinite(discount) || discount <= 0 || !Number.isFinite(terminal) || discount <= terminal) {
    output.value = 'Discount rate must be positive and above terminal growth.';
    return;
  }
  if (!validGrowth) {
    output.value = 'Enter a growth rate above −100%.';
    return;
  }
  if (!base) {
    output.value = 'Valuation requires positive reported FCF and shares.';
    return;
  }
  if (!Number.isFinite(cash)) {
    output.value = 'Projection inputs exceed the calculator range.';
    return;
  }
  const terminalValue = cash * (1 + terminal) / (discount - terminal) / (1 + discount) ** 5;
  const perShare = (value + terminalValue) / base.shares;
  output.value = Number.isFinite(perShare)
    ? `Estimated value: ${formatCurrency(perShare, currentCurrency || 'USD', false)} per share`
    : 'Inputs exceed calculator range.';
}

byId('chartWindow').onchange = renderCharts;
byId('growth').oninput = updateProjection;
byId('discount').oninput = updateProjection;
byId('terminal').oninput = updateProjection;
byId('fcfWindow').onchange = updateProjection;
loadProviders();
