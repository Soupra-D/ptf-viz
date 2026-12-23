/* Folio frontend — dependency-free except for the vendored Chart.js. */
'use strict';

const PERIODS = ['1D', '1W', '1M', '3M', '6M', 'YTD', '1Y', '5Y', 'ALL'];
const OVERVIEW_PERIODS = ['1D', '1W', '1M', '1Y', '5Y', 'ALL'];
const PERIOD_LABEL = {
  '1D': '1 day', '1W': '1 week', '1M': '1 month', '3M': '3 months',
  '6M': '6 months', 'YTD': 'YTD', '1Y': '1 year', '5Y': '5 years', 'ALL': 'All time',
};
const BUCKET_COLORS = { CTO: '#4f46e5', PEA: '#059669', BTC: '#f59e0b' };
const BUCKET_SUBTITLE = {
  CTO: 'DEFAULT account · excluding BTC',
  PEA: 'PEA account',
  BTC: 'Bitcoin holdings',
};
const COLORS = {
  accent: '#4f46e5', accentSoft: 'rgba(79,70,229,.08)', green: '#059669',
  red: '#dc2626', amber: '#f59e0b', slate: '#94a3b8', slateDark: '#475569',
  blue: '#2563eb', violet: '#7c3aed', teal: '#0d9488', pink: '#db2777',
};
const PALETTE = ['#4f46e5', '#059669', '#f59e0b', '#0ea5e9', '#8b5cf6', '#ec4899',
  '#14b8a6', '#f97316', '#64748b', '#a855f7', '#22c55e', '#eab308'];

const state = {
  route: 'overview',
  overviewPeriod: '1Y',
  comparePeriod: '1Y',
  compareScopes: ['cto', 'pea', 'btc'],
  compareTicker: '',
  compare: null,
  compareRequest: 0,
  friends: null,
  friendsSearch: '',
  friendsPolling: null,
  friendCompareId: null,
  friendCompareName: '',
  friendComparePeriod: '1Y',
  friendCompareOwnScopes: ['cto', 'pea', 'btc'],
  friendCompareFriendScopes: ['cto', 'pea', 'btc'],
  friendCompare: null,
  friendCompareRequest: 0,
  friendCompareExpiresAt: null,
  friendCompareTimer: null,
  holdingsBucket: 'ALL',
  holdingsSearch: '',
  tx: { limit: 50, offset: 0, account: '', type: '', q: '' },
  txTotal: 0,
  summary: null,
  holdings: [],
  instruments: [],
  settings: null,
  presets: [],
  facets: { accounts: [], types: [] },
  stats: null,
  refresh: null,
  empty: true,
  polling: null,
  importPreview: null,
  importFilename: 'upload.csv',
  importHasFile: false,
  reopenAdvanced: null,
  charts: {},
};

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

const eurFmt = new Intl.NumberFormat('en-IE', { style: 'currency', currency: 'EUR', minimumFractionDigits: 2, maximumFractionDigits: 2 });
const eurFmt0 = new Intl.NumberFormat('en-IE', { style: 'currency', currency: 'EUR', minimumFractionDigits: 0, maximumFractionDigits: 0 });
const numFmt = new Intl.NumberFormat('en-IE', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

function isNum(v) { return typeof v === 'number' && Number.isFinite(v); }
function money(v, digits = 2) {
  if (!isNum(v)) return '—';
  return digits === 0 ? eurFmt0.format(v) : eurFmt.format(v);
}
function signedMoney(v) {
  if (!isNum(v)) return '—';
  return (v > 0 ? '+' : '') + money(v);
}
function pct(v, digits = 2) {
  if (!isNum(v)) return '—';
  return (v > 0 ? '+' : '') + (v * 100).toFixed(digits) + '%';
}
function pctPlain(v, digits = 2) {
  if (!isNum(v)) return '—';
  return (v * 100).toFixed(digits) + '%';
}
function ratio(v, digits = 2) {
  if (!isNum(v)) return '—';
  return v.toFixed(digits);
}
function number(v, digits = 2) {
  if (!isNum(v)) return '—';
  return new Intl.NumberFormat('en-IE', { minimumFractionDigits: 0, maximumFractionDigits: digits }).format(v);
}
function signClass(v) {
  if (!isNum(v) || Math.abs(v) < 1e-12) return 'flat';
  return v > 0 ? 'pos' : 'neg';
}
function signClassPlain(v) {
  if (!isNum(v) || Math.abs(v) < 1e-12) return 'flat';
  return v > 0 ? 'positive' : 'negative';
}
function parseDate(value) {
  if (!value) return null;
  const d = new Date(value.length <= 10 ? value + 'T00:00:00' : value);
  return Number.isNaN(d.getTime()) ? null : d;
}
function dateLong(value) {
  const d = parseDate(value);
  if (!d) return '—';
  return d.toLocaleDateString('en-GB', { day: '2-digit', month: 'short', year: 'numeric' });
}
function dateShort(value) {
  const d = parseDate(value);
  if (!d) return '—';
  return d.toLocaleDateString('en-GB', { day: '2-digit', month: 'short' });
}
function dateTime(value) {
  const d = parseDate(value);
  if (!d) return '—';
  return d.toLocaleDateString('en-GB', { day: '2-digit', month: 'short', year: 'numeric' }) +
    ' ' + d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
}
function timeAgo(value) {
  const d = parseDate(value);
  if (!d) return 'never';
  const seconds = Math.max(0, Math.round((Date.now() - d.getTime()) / 1000));
  if (seconds < 60) return 'just now';
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} h ago`;
  return `${Math.floor(seconds / 86400)} d ago`;
}
function initials(name) {
  const words = String(name || '?').replace(/[^A-Za-z0-9 ]+/g, ' ').trim().split(/\s+/).filter(Boolean);
  if (!words.length) return '?';
  if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
  return (words[0][0] + words[1][0]).toUpperCase();
}
function bucketClass(bucket) { return bucket === 'PEA' ? 'pea' : bucket === 'BTC' ? 'btc' : ''; }
function periodRangeLabel(row) {
  if (!row || !row.start) return '';
  return `${dateShort(row.start)} – ${dateShort(row.end)}`;
}

async function api(path, options = {}) {
  const opts = { headers: {}, ...options };
  if (opts.body !== undefined && typeof opts.body !== 'string') {
    opts.body = JSON.stringify(opts.body);
    opts.headers['Content-Type'] = 'application/json';
  }
  const response = await fetch(path, opts);
  if (response.status === 401) {
    const next = location.pathname + location.search + location.hash;
    location.replace('/login.html?next=' + encodeURIComponent(next));
    throw new Error('Session expired. Sign in again.');
  }
  let data = null;
  const text = await response.text();
  try { data = text ? JSON.parse(text) : null; } catch (_) { data = null; }
  if (!response.ok) {
    const message = (data && (data.error || data.message)) || `Request failed (${response.status})`;
    throw new Error(message);
  }
  return data;
}

let toastTimer = null;
function toast(message, isError = false) {
  const node = $('#toast');
  if (!node) return;
  node.textContent = message;
  node.classList.toggle('error', !!isError);
  node.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.remove('show'), isError ? 5000 : 3200);
}

// ---------------------------------------------------------------------------
// Charts
// ---------------------------------------------------------------------------

function setupCharts() {
  if (typeof Chart === 'undefined') return;
  Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
  Chart.defaults.font.size = 11;
  Chart.defaults.color = '#64748b';
  Chart.defaults.borderColor = 'rgba(148,163,184,.14)';
  Chart.defaults.animation = false;
  Chart.defaults.responsive = true;
  Chart.defaults.maintainAspectRatio = false;
  Chart.defaults.plugins.legend.display = false;
}

function destroyChart(id) {
  if (state.charts[id]) {
    try { state.charts[id].destroy(); } catch (_) { /* noop */ }
    delete state.charts[id];
  }
}

function tooltipConfig(titleFn, labelFn) {
  return {
    backgroundColor: '#0f172a', titleColor: '#f1f5f9', bodyColor: '#cbd5e1',
    padding: 10, cornerRadius: 8, boxPadding: 4, usePointStyle: true,
    titleFont: { size: 12, weight: '600' }, bodyFont: { size: 12 },
    callbacks: { title: titleFn, label: labelFn },
  };
}

function lineChart(id, labels, datasets, opts = {}) {
  if (typeof Chart === 'undefined') return;
  destroyChart(id);
  const canvas = document.getElementById(id);
  if (!canvas) return;
  const valueFormat = opts.valueFormat || ((v) => (v == null ? '—' : Number(v).toFixed(2)));
  const tickFormat = opts.tickFormat || ((v) => Number(v).toFixed(0));
  const chartDatasets = datasets.map((ds) => ({
    label: ds.label,
    data: ds.data,
    borderColor: ds.color,
    backgroundColor: ds.fill ? ds.fillColor || COLORS.accentSoft : ds.color,
    fill: ds.fill ? { target: 'origin' } : false,
    borderWidth: ds.width || 2,
    borderDash: ds.dashed ? [6, 4] : [],
    tension: 0.25,
    pointRadius: 0,
    pointHoverRadius: 4,
    pointBackgroundColor: ds.color,
    pointBorderColor: '#fff',
    pointBorderWidth: 1.5,
    spanGaps: true,
  }));
  state.charts[id] = new Chart(canvas, {
    type: 'line',
    data: { labels, datasets: chartDatasets },
    options: {
      interaction: { mode: 'index', intersect: false },
      layout: { padding: { top: 6, right: 6 } },
      plugins: {
        legend: {
          display: opts.legend !== false && datasets.length > 1,
          position: 'bottom',
          labels: { usePointStyle: true, pointStyle: 'circle', boxWidth: 7, boxHeight: 7, padding: 16, color: '#475569', font: { size: 11.5 } },
        },
        tooltip: tooltipConfig(
          (items) => {
            const raw = labels[items[0].dataIndex];
            return opts.titleFormat ? opts.titleFormat(raw) : dateLong(raw);
          },
          (item) => `${item.dataset.label}: ${valueFormat(item.parsed.y)}`,
        ),
      },
      scales: {
        x: {
          grid: { display: false }, border: { display: false },
          ticks: {
            maxTicksLimit: opts.maxTicks || 8, maxRotation: 0, autoSkip: true,
            color: '#94a3b8', font: { size: 10.5 },
            callback(value) {
              const raw = labels[value];
              if (raw == null) return '';
              return opts.labelFormat ? opts.labelFormat(raw) : dateShort(raw);
            },
          },
        },
        y: {
          grid: { color: 'rgba(148,163,184,.14)', drawTicks: false }, border: { display: false },
          ticks: { padding: 8, color: '#94a3b8', font: { size: 10.5 }, callback: tickFormat },
        },
      },
    },
  });
}

function barChart(id, labels, datasets, opts = {}) {
  if (typeof Chart === 'undefined') return;
  destroyChart(id);
  const canvas = document.getElementById(id);
  if (!canvas) return;
  const tickFormat = opts.tickFormat || ((v) => `${Number(v).toFixed(0)}%`);
  const grouped = datasets.length > 1;
  const chartDatasets = datasets.map((ds) => ({
    label: ds.label,
    data: ds.data,
    backgroundColor: ds.colors || ds.color || COLORS.accent,
    borderRadius: 5,
    borderSkipped: false,
    maxBarThickness: 38,
  }));
  const tightBars = grouped ? [{
    id: 'tightBars',
    beforeDatasetsDraw(chart) {
      const metas = chart.data.datasets.map((_, idx) => chart.getDatasetMeta(idx));
      if (metas.some((meta) => meta.hidden)) return;
      const count = Math.max(...metas.map((meta) => meta.data.length));
      for (let i = 0; i < count; i += 1) {
        const els = metas.map((meta) => meta.data[i]).filter((el) => el && isNum(el.x) && isNum(el.width));
        if (els.length !== metas.length) continue;
        const center = els.reduce((sum, el) => sum + el.x, 0) / els.length;
        const current = Math.abs(els[els.length - 1].x - els[0].x);
        const desired = Math.max(...els.map((el) => el.width)) + 4;
        if (current <= desired) continue;
        const step = desired * Math.sign(els[els.length - 1].x - els[0].x || 1);
        els.forEach((el, idx) => {
          el.x = center + (idx - (els.length - 1) / 2) * step;
        });
      }
    },
  }] : [];
  state.charts[id] = new Chart(canvas, {
    type: 'bar',
    data: { labels, datasets: chartDatasets },
    plugins: tightBars,
    options: {
      categoryPercentage: 0.8,
      barPercentage: grouped ? 1 : 0.9,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: {
          display: opts.legend !== false && datasets.length > 1,
          position: 'bottom',
          labels: { usePointStyle: true, pointStyle: 'rectRounded', boxWidth: 8, boxHeight: 8, padding: 16, color: '#475569', font: { size: 11.5 } },
        },
        tooltip: tooltipConfig(
          (items) => String(items[0].label),
          opts.tooltipLabel || ((item) => `${item.dataset.label}: ${item.parsed.y == null ? '—' : (item.parsed.y > 0 ? '+' : '') + Number(item.parsed.y).toFixed(2) + '%'}`),
        ),
      },
      scales: {
        x: { grid: { display: false }, border: { display: false }, ticks: { color: '#94a3b8', font: { size: 10.5 } } },
        y: {
          grid: { color: 'rgba(148,163,184,.14)', drawTicks: false }, border: { display: false },
          ticks: { padding: 8, color: '#94a3b8', font: { size: 10.5 }, callback: tickFormat },
        },
      },
    },
  });
}

function doughnutChart(id, labels, values, colors, labelsFull) {
  if (typeof Chart === 'undefined') return;
  destroyChart(id);
  const canvas = document.getElementById(id);
  if (!canvas) return;
  state.charts[id] = new Chart(canvas, {
    type: 'doughnut',
    data: {
      labels,
      datasets: [{ data: values, backgroundColor: colors, borderColor: '#fff', borderWidth: 3, hoverOffset: 5 }],
    },
    options: {
      cutout: '70%',
      plugins: {
        legend: { display: false },
        tooltip: {
          ...tooltipConfig(
            (items) => (labelsFull && labelsFull[items[0].dataIndex]) || items[0].label,
            (item) => {
              const total = item.dataset.data.reduce((a, b) => a + b, 0);
              const share = total ? item.parsed / total : 0;
              return `${money(item.parsed)} · ${(share * 100).toFixed(1)}%`;
            },
          ),
        },
      },
    },
  });
}

// ---------------------------------------------------------------------------
// Refresh state / banners
// ---------------------------------------------------------------------------

function renderRefreshWidget(status) {
  state.refresh = status || null;
  const box = $('#refreshBox');
  const title = $('#refreshTitle');
  const text = $('#refreshText');
  if (box && title && text) {
    box.classList.remove('busy', 'error');
    if (status && status.running) {
      box.classList.add('busy');
      title.textContent = 'Refreshing prices';
      text.textContent = status.total
        ? `${status.done}/${status.total}${status.current ? ' · ' + status.current : ''}`
        : (status.message || 'Starting…');
    } else if (status && status.errors && status.errors.length) {
      box.classList.add('error');
      title.textContent = 'Market data issues';
      text.textContent = `${status.errors.length} instrument${status.errors.length > 1 ? 's' : ''} failed`;
    } else if (state.stats && state.stats.last_refresh) {
      title.textContent = 'Market data';
      text.textContent = `Updated ${timeAgo(state.stats.last_refresh)}`;
    } else {
      title.textContent = 'Market data';
      text.textContent = 'Not loaded';
    }
  }
  renderBanner();
}

function renderBanner() {
  const container = $('#globalBanner');
  if (!container) return;
  const status = state.refresh;
  const parts = [];
  if (status && status.running) {
    parts.push(`<div class="banner"><span>Fetching market prices… ${esc(status.total ? status.done + '/' + status.total : '')}</span></div>`);
  } else if (status && status.errors && status.errors.length) {
    const names = status.errors.slice(0, 4).map((e) => e.symbol).join(', ');
    parts.push(`<div class="banner warn"><span>Some instruments could not be refreshed: ${esc(names)}${status.errors.length > 4 ? '…' : ''}. Check Settings → Instrument mapping.</span><button class="btn ghost small" data-action="refresh" type="button">Retry</button></div>`);
  } else if (!state.empty && state.stale) {
    parts.push(`<div class="banner warn"><span>Market prices are more than 6 hours old.</span><button class="btn ghost small" data-action="refresh" type="button">Refresh prices</button></div>`);
  }
  container.innerHTML = parts.join('');
}

async function refreshState() {
  const data = await api('/api/state');
  state.empty = !!data.empty;
  state.stats = data.stats;
  state.settings = data.settings;
  state.presets = data.presets || [];
  state.facets = data.facets || { accounts: [], types: [] };
  state.stale = !!data.stale;
  // Any server-side data change invalidates the cached client summary.
  state.summary = null;
  state.compare = null;
  renderRefreshWidget(data.refreshing);
  updateModePill();
  return data;
}

function updateModePill() {
  const pill = $('#modePill');
  if (!pill) return;
  let label = 'EUR';
  if (state.summary && !state.summary.empty) {
    label = state.summary.mode === 'full' ? 'EUR · incl. cash' : 'EUR · holdings only';
  } else if (state.settings) {
    label = state.settings.include_cash === '0' || state.settings.include_cash === 'off'
      ? 'EUR · holdings only' : 'EUR · incl. cash';
  }
  pill.textContent = label;
}

function startPolling() {
  if (state.polling) return;
  const tick = async () => {
    try {
      const data = await api('/api/refresh/status');
      state.stale = !!data.stale;
      renderRefreshWidget({ ...data.status, stale: data.stale });
      if (!data.status.running) {
        stopPolling();
        try { await refreshState(); } catch (_) { /* noop */ }
        await reloadCurrentView();
        if (data.status.message) toast(data.status.message);
        if (state.route === 'settings') loadSettings().catch(() => {});
      }
    } catch (_) { /* keep polling */ }
  };
  state.polling = setInterval(tick, 1500);
  setTimeout(tick, 400);
}

function stopPolling() {
  if (state.polling) {
    clearInterval(state.polling);
    state.polling = null;
  }
}

async function triggerRefresh(force = true) {
  try {
    const data = await api('/api/refresh', { method: 'POST', body: { force } });
    renderRefreshWidget(data.status);
    startPolling();
    toast('Refreshing market data…');
  } catch (err) {
    toast(err.message, true);
  }
}

// ---------------------------------------------------------------------------
// Navigation
// ---------------------------------------------------------------------------

const VIEW_META = {
  overview: ['Overview', 'Your portfolio at a glance'],
  compare: ['Compare', 'Benchmark your portfolio against an index or ETF'],
  friends: ['Friends', 'Add friends and compare your portfolios'],
  holdings: ['Holdings', 'Positions, cost basis and current value'],
  activity: ['Activity', 'All imported transactions'],
  import: ['Import', 'Load and deduplicate transaction history'],
  settings: ['Settings', 'Valuation, market data and instrument mapping'],
};

async function route() {
  const hash = (location.hash || '#overview').replace(/^#/, '');
  const view = VIEW_META[hash] ? hash : 'overview';
  state.route = view;
  if (view === 'friends') startFriendsPolling();
  else stopFriendsPolling();
  $$('.nav-item').forEach((item) => item.classList.toggle('active', item.dataset.view === view));
  $$('.view').forEach((section) => {
    const active = section.dataset.view === view;
    section.hidden = !active;
    section.classList.toggle('active', active);
  });
  const [title, subtitle] = VIEW_META[view];
  $('#viewTitle').textContent = title;
  $('#viewSubtitle').textContent = subtitle;
  window.scrollTo({ top: 0, behavior: 'instant' in window ? 'instant' : 'auto' });
  try {
    await reloadCurrentView();
  } catch (err) {
    toast(err.message, true);
  }
}

async function reloadCurrentView() {
  if (state.route === 'overview') await loadOverview();
  else if (state.route === 'compare') {
    if (state.compareTicker) await loadCompare(state.compareTicker, state.comparePeriod);
    else await enterCompare();
  }
  else if (state.route === 'friends') await loadFriends();
  else if (state.route === 'holdings') await loadHoldings();
  else if (state.route === 'activity') await loadActivity();
  else if (state.route === 'import') { await loadImportHistory(); await refreshState(); }
  else if (state.route === 'settings') await loadSettings();
}

// ---------------------------------------------------------------------------
// Overview
// ---------------------------------------------------------------------------

function renderWarnings(containerId, warnings) {
  const node = document.getElementById(containerId);
  if (!node) return;
  if (!warnings || !warnings.length) { node.innerHTML = ''; return; }
  node.innerHTML = `<div class="warnings">${warnings.map((text) => `<div class="warning">${esc(text)}</div>`).join('')}</div>`;
}

async function loadOverview() {
  const data = await api('/api/summary');
  state.summary = data;
  updateModePill();
  if (data.refreshing) renderRefreshWidget({ ...data.refreshing, stale: state.refresh ? state.refresh.stale : false });
  if (data.empty) {
    state.empty = true;
    $('#overviewEmpty').hidden = false;
    $('#overviewContent').hidden = true;
    return;
  }
  state.empty = false;
  state.holdings = data.holdings || [];
  $('#overviewEmpty').hidden = true;
  $('#overviewContent').hidden = false;
  renderOverview(data);
  await loadPerformance(state.overviewPeriod);
  if (data.refreshing && data.refreshing.running) startPolling();
}

function renderOverview(s) {
  const periods = s.periods || {};
  const risk = s.risk || {};
  const all = periods.ALL || {};
  const buckets = s.buckets || {};
  const start = s.inception ? dateLong(s.inception) : '';
  $('#hero').innerHTML = `
    <div>
      <div class="hero-totals">
        <div class="hero-total">
          <div class="hero-label">Total</div>
          <div class="hero-value">${money(s.total_value)}</div>
        </div>
      </div>
      <div class="hero-delta">
        <span class="sub">Total portfolio value including cash · since ${esc(start)}</span>
      </div>
      ${s.mode === 'holdings' ? '<div class="hero-delta"><span class="sub">Holdings-only valuation: cash deposits/withdrawals are not included.</span></div>' : ''}
    </div>
    <div class="hero-side">
      <div class="hero-stat"><span>All-time return</span><strong>${pct(all.return)}</strong><small>TWR, net of cash flows</small></div>
      <div class="hero-stat"><span>Annualised return</span><strong>${pct(risk.cagr)}</strong><small>CAGR since inception</small></div>
      <div class="hero-stat"><span>Volatility</span><strong>${isNum(risk.volatility) ? pctPlain(risk.volatility) : '—'}</strong><small>Annualised, daily returns</small></div>
      <div class="hero-stat"><span>Max drawdown</span><strong>${isNum(risk.max_drawdown) ? pctPlain(risk.max_drawdown) : '—'}</strong><small>Peak to trough</small></div>
    </div>`;

  renderBucketHeroes(s);

  const income = s.income || {};
  const positionsCount = (s.holdings || []).length;
  const kpiHtml = [
    { label: 'Realised P&L', value: signedMoney(income.realized), cls: signClass(income.realized), sub: 'Sale proceeds minus cost of shares sold' },
    { label: 'Unrealised P&L', value: signedMoney(income.unrealized), cls: signClass(income.unrealized), sub: 'Market value minus cost of open positions' },
    { label: 'Net invested', value: money(s.invested), sub: `Deposits ${money(income.deposits, 0)} · withdrawals ${money(income.withdrawals, 0)}` },
    { label: 'Cash balance', value: money(s.cash), sub: s.mode === 'full' ? 'Included in portfolio value' : 'Not included in valuation' },
    { label: 'Income received', value: money(income.income), cls: income.income > 0 ? 'positive' : '', sub: `Dividends ${money(income.dividends, 0)} · interest ${money(income.interest, 0)}` },
    { label: 'Fees & taxes', value: signedMoney((income.fees || 0) + (income.taxes || 0)), cls: ((income.fees || 0) + (income.taxes || 0)) < 0 ? 'negative' : '', sub: `Fees ${money(income.fees, 0)} · taxes ${money(income.taxes, 0)}` },
    { label: 'Positions', value: String(positionsCount), sub: `${s.allocation ? Object.keys(s.allocation.by_asset || {}).length : 0} asset classes` },
  ].map((k) => `<div class="kpi"><div class="kpi-label">${esc(k.label)}</div><div class="kpi-value ${k.cls || ''}">${k.value}</div><div class="kpi-sub">${k.sub}</div></div>`).join('');
  $('#kpis').innerHTML = kpiHtml;

  $('#periodGrid').innerHTML = OVERVIEW_PERIODS.map((key) => {
    const p = periods[key] || {};
    let sub = '—';
    if (key === '1D') sub = 'last session';
    else if (p.partial) sub = 'partial history';
    else if (isNum(p.annualized) && ['1Y', '5Y', 'ALL'].includes(key)) sub = `ann. ${pct(p.annualized)}`;
    else sub = ' ';
    return `<div class="period-cell ${p.partial ? 'partial' : ''}" title="${esc(periodRangeLabel(p))}">
      <div class="p-label">${esc(PERIOD_LABEL[key] || key)}</div>
      <div class="p-value ${signClass(p.return)}">${pct(p.return)}</div>
      <div class="p-sub">${esc(sub)}${p.partial ? ' <span class="badge amber sm">since inception</span>' : ''}</div>
    </div>`;
  }).join('');

  $('#bucketCards').innerHTML = ['CTO', 'PEA', 'BTC'].map((key) => {
    const b = buckets[key] || {};
    const p = b.periods || {};
    const share = isNum(s.total_value) && s.total_value > 0 && isNum(b.value) ? b.value / s.total_value : null;
    return `<div class="bucket-card bucket-${key.toLowerCase()}">
      <div class="bucket-head">
        <div class="bucket-title">
          <div class="bucket-icon">${key === 'CTO' ? 'C' : key === 'PEA' ? 'P' : '₿'}</div>
          <div><strong>${key}</strong><span>${esc(BUCKET_SUBTITLE[key])}</span></div>
        </div>
        <span class="badge neutral sm">${isNum(share) ? pctPlain(share, 1) + ' of portfolio' : '—'}</span>
      </div>
      <div class="bucket-value">${money(b.holdings)}</div>
      <div class="bucket-meta">
        <div><span>Realised P&L</span><strong class="${signClass(b.realized)}">${signedMoney(b.realized)}</strong></div>
        <div><span>Unrealised P&L</span><strong class="${signClass(b.unrealized)}">${signedMoney(b.unrealized)}</strong></div>
        <div><span>Net invested</span><strong>${money(b.invested)}</strong></div>
        <div><span>${key === 'BTC' ? 'Market value' : 'Cash'}</span><strong>${money(key === 'BTC' ? b.value : b.cash)}</strong></div>
        <div><span>All-time TWR</span><strong class="${signClass(p.ALL && p.ALL.return)}">${pct(p.ALL && p.ALL.return)}</strong></div>
      </div>
      <div class="bucket-periods">
        ${['1D', '1M', '1Y', 'ALL'].map((k) => `<div><span>${k === 'ALL' ? 'ALL' : k}</span><strong class="${signClass(p[k] && p[k].return)}">${pct(p[k] && p[k].return)}</strong></div>`).join('')}
      </div>
    </div>`;
  }).join('');

  renderAllocation(s);
  renderAnnualChart(s.annual_returns || [], s.october_returns || []);
  renderOverviewHoldings(s.holdings || []);
  renderWarnings('overviewWarnings', s.warnings || []);
}

function renderBucketHeroes(s) {
  const container = $('#bucketHeroes');
  if (!container) return;
  const buckets = s.buckets || {};
  const keys = ['CTO', 'PEA', 'BTC'].filter((key) => {
    const b = buckets[key];
    if (!b) return false;
    if (typeof b.active === 'boolean') return b.active;
    return ['value', 'holdings', 'cash', 'invested', 'realized', 'income']
      .some((field) => Math.abs(Number(b[field]) || 0) > 1e-9);
  });
  if (!keys.length) {
    container.hidden = true;
    container.innerHTML = '';
    return;
  }
  container.hidden = false;
  container.innerHTML = keys.map((key) => {
    const b = buckets[key] || {};
    const periods = b.periods || {};
    const all = periods.ALL || {};
    const risk = b.risk || {};
    return `<section class="bucket-hero bucket-hero-${key.toLowerCase()}">
      <div class="bucket-hero-main">
        <div class="bucket-hero-title">
          <span class="bucket-hero-icon">${key === 'CTO' ? 'C' : key === 'PEA' ? 'P' : '₿'}</span>
          <div>
            <span class="hero-label">${key}</span>
          </div>
        </div>
        <div class="bucket-hero-value">${money(b.value)}</div>
      </div>
      <div class="hero-side bucket-hero-stats">
        <div class="hero-stat"><span>All-time return</span><strong>${pct(all.return)}</strong><small>TWR, net of cash flows</small></div>
        <div class="hero-stat"><span>Annualised return</span><strong>${pct(risk.cagr)}</strong><small>CAGR since inception</small></div>
        <div class="hero-stat"><span>Volatility</span><strong>${isNum(risk.volatility) ? pctPlain(risk.volatility) : '—'}</strong><small>Annualised, daily returns</small></div>
        <div class="hero-stat"><span>Max drawdown</span><strong>${isNum(risk.max_drawdown) ? pctPlain(risk.max_drawdown) : '—'}</strong><small>Peak to trough</small></div>
      </div>
    </section>`;
  }).join('');
}

function renderAllocation(s) {
  const byBucket = (s.allocation && s.allocation.by_bucket) || {};
  const keys = ['CTO', 'PEA', 'BTC'].filter((k) => (byBucket[k] || 0) > 0.005);
  const values = keys.map((k) => byBucket[k]);
  const colors = keys.map((k) => BUCKET_COLORS[k]);
  const total = values.reduce((a, b) => a + b, 0);
  $('#allocLegend').innerHTML = keys.length ? keys.map((k) => {
    const value = byBucket[k];
    return `<div class="legend-item"><span class="legend-dot" style="--c:${BUCKET_COLORS[k]}"></span><strong>${k}</strong><span>${money(value, 0)} · ${total ? (value / total * 100).toFixed(1) : '0.0'}%</span></div>`;
  }).join('') : '<span class="muted">No positions yet</span>';
  if (!keys.length) {
    destroyChart('allocChart');
    return;
  }
  doughnutChart('allocChart', keys, values, colors, keys.map((k) => `${k} — ${BUCKET_SUBTITLE[k]}`));
}

function renderAnnualChart(rows, octoberRows) {
  const years = $('#meanYears');
  const windows = [[rows, '#mean'], [octoberRows, '#octMean']].map(([periods, prefix]) => {
    const complete = periods.filter(r => !r.partial && isNum(r.portfolio));
    function showWindow(suffix, n) {
      const sample = Number.isSafeInteger(n) && n > 0 ? complete.slice(-n) : [];
      const count = sample.length;
      const coverage = count < n ? ` (${count} of ${n} years)` : '';
      $(prefix + suffix).textContent = count ? pct(sample.reduce((sum, r) => sum + r.portfolio, 0) / count) + coverage : '—';
    }
    showWindow('5', 5);
    showWindow('10', 10);
    return showWindow;
  });
  years.oninput = () => windows.forEach(showWindow => showWindow('Custom', years.valueAsNumber));
  years.oninput();
  const labels = [...new Set([...rows, ...octoberRows].map(r => r.year))].sort((a, b) => a - b);
  const series = [octoberRows, rows].map(periods => new Map(periods.map(r => [r.year, r])));
  const datasets = series.map((periods, i) => ({
    label: i === 0 ? 'Since Start YoY' : 'Calendar YoY',
    color: i === 0 ? COLORS.accent : COLORS.green,
    data: labels.map(year => periods.get(year)?.portfolio ?? null),
  }));
  barChart('annualChart', labels, datasets, {
    tickFormat: v => pctPlain(v, 0), tooltipLabel: item => {
      const r = series[item.datasetIndex].get(labels[item.dataIndex]);
      return `${item.dataset.label}: ${pct(r.portfolio)} · ${r.start} to ${r.end}${r.partial ? ' (partial)' : ''}`;
    },
  });
}

function renderOverviewHoldings(rows) {
  const container = $('#overviewHoldings');
  if (!container) return;
  if (!rows.length) {
    container.innerHTML = '<div class="placeholder">No holdings yet. Import transactions to see positions.</div>';
    return;
  }
  const top = rows.slice(0, 8);
  container.innerHTML = `<table class="data">
    <thead><tr><th>Asset</th><th>Bucket</th><th class="right">Value</th><th class="right">Weight</th><th class="right">P&L</th></tr></thead>
    <tbody>${top.map((r) => `<tr>
      <td><div class="asset-cell"><div class="asset-avatar ${bucketClass(r.bucket)}">${esc(initials(r.name))}</div><div><strong>${esc(r.name)}</strong><span>${esc(r.symbol)} ${r.stale ? '<span class="badge amber sm">no price</span>' : ''}</span></div></div></td>
      <td><span class="badge ${r.bucket === 'PEA' ? 'positive' : r.bucket === 'BTC' ? 'amber' : 'blue'} sm">${esc(r.bucket)}</span></td>
      <td class="right num">${money(r.market_value)}</td>
      <td class="right num">${isNum(r.weight) ? pctPlain(r.weight, 1) : '—'}</td>
      <td class="right num"><span class="badge ${signClassPlain(r.pnl)} sm">${signedMoney(r.pnl)}</span></td>
    </tr>`).join('')}</tbody></table>`;
}

async function loadPerformance(period) {
  state.overviewPeriod = period;
  $$('#perfTabs button').forEach((btn) => btn.classList.toggle('active', btn.dataset.period === period));
  try {
    const data = await api('/api/performance?period=' + encodeURIComponent(period));
    if (data.empty) return;
    const points = data.series || [];
    const labels = points.map((p) => p.date);
    const values = points.map((p) => p.value);
    lineChart('perfChart', labels, [{ label: 'Portfolio (indexed)', data: values, color: COLORS.accent, fill: true, fillColor: COLORS.accentSoft }], {
      legend: false,
      valueFormat: (v) => Number(v).toFixed(2),
      tickFormat: (v) => Number(v).toFixed(0),
    });
  } catch (err) {
    toast(err.message, true);
  }
}

// ---------------------------------------------------------------------------
// Compare
// ---------------------------------------------------------------------------

function fillPresets() {
  const chips = $('#presetChips');
  const datalist = $('#tickerList');
  if (chips && !chips.dataset.filled) {
    chips.innerHTML = (state.presets || []).map((p) =>
      `<button type="button" class="chip" data-ticker="${esc(p.ticker)}">${esc(p.name)}<small>${esc(p.ticker)}</small></button>`
    ).join('');
    chips.dataset.filled = '1';
  }
  if (datalist && !datalist.dataset.filled) {
    datalist.innerHTML = (state.presets || []).map((p) =>
      `<option value="${esc(p.ticker)}">${esc(p.name)}</option>`
    ).join('');
    datalist.dataset.filled = '1';
  }
}

async function enterCompare() {
  fillPresets();
  const input = $('#tickerInput');
  if (input && !input.value && state.settings && state.settings.default_benchmark) {
    input.value = state.settings.default_benchmark;
  }
  if (state.compareTicker) {
    if (input) input.value = state.compareTicker;
    await loadCompare(state.compareTicker, state.comparePeriod);
  } else if (input && input.value && !state.compare) {
    state.compareTicker = input.value;
    await loadCompare(input.value, state.comparePeriod);
  } else {
    $('#compareEmpty').hidden = false;
    $('#compareContent').hidden = true;
  }
}

function normalizeCompareScopes(scopes) {
  const list = Array.isArray(scopes)
    ? scopes
    : String(scopes || '').toLowerCase().split(/[^a-z]+/).filter(Boolean);
  const ordered = ['cto', 'pea', 'btc'].filter((key) => list.includes(key));
  return ordered.length ? ordered : ['cto', 'pea', 'btc'];
}

function syncCompareScopeChecks(scopes = state.compareScopes) {
  const selected = new Set(normalizeCompareScopes(scopes));
  $$('#compareScopes input[type="checkbox"]').forEach((input) => {
    input.checked = selected.has(input.value);
  });
}

async function loadCompare(ticker, period, scopes = state.compareScopes) {
  ticker = String(ticker || '').trim();
  if (!ticker) { toast('Enter a ticker or choose a preset', true); return; }
  const selected = normalizeCompareScopes(scopes);
  const scopeParam = selected.length === 3 ? 'all' : selected.join(',');
  const request = ++state.compareRequest;
  state.compareTicker = ticker;
  state.comparePeriod = period;
  state.compareScopes = selected;
  const btn = $('#compareBtn');
  if (btn) { btn.disabled = true; btn.textContent = 'Comparing…'; }
  $$('#comparePeriods button').forEach((b) => b.classList.toggle('active', b.dataset.period === period));
  syncCompareScopeChecks(selected);
  const info = $('#tickerInfo');
  if (info) info.innerHTML = `<span class="muted">Resolving <code>${esc(ticker)}</code> and loading prices…</span>`;
  try {
    const data = await api(`/api/compare?ticker=${encodeURIComponent(ticker)}&period=${encodeURIComponent(period)}&scope=${encodeURIComponent(scopeParam)}`);
    if (request !== state.compareRequest) return;
    if (data.empty) {
      state.compare = null;
      $('#compareEmpty').hidden = false;
      $('#compareContent').hidden = true;
      if (info) info.innerHTML = `<span class="badge amber">${esc(data.error || 'Import transactions first.')}</span>`;
      return;
    }
    state.compare = data;
    $('#compareEmpty').hidden = true;
    $('#compareContent').hidden = false;
    if (info) info.innerHTML = '';
    renderCompare(data);
  } catch (err) {
    if (request !== state.compareRequest) return;
    state.compare = null;
    $('#compareContent').hidden = true;
    $('#compareEmpty').hidden = false;
    if (info) info.innerHTML = `<span class="badge negative">${esc(err.message)}</span>`;
    toast(err.message, true);
  } finally {
    if (request === state.compareRequest && btn) { btn.disabled = false; btn.textContent = 'Compare'; }
  }
}

function renderCompare(c) {
  const bench = c.benchmark || {};
  const stats = c.stats || {};
  const row = (c.periods || {})[c.period] || {};
  const scopeLabel = c.scope_label || 'Portfolio';
  const currencyNote = bench.currency && bench.currency !== 'EUR' ? ` · ${esc(bench.currency)} → EUR` : '';
  const confidence = bench.status === 'low_confidence'
    ? '<span class="badge amber sm">low-confidence match — check ticker</span>' : '';
  $('#benchmarkHeader').innerHTML = `<div class="benchmark-head">
    <div class="benchmark-title">
      <div class="benchmark-logo">${esc(initials(bench.name))}</div>
      <div>
        <strong>${esc(bench.name)}</strong>
        <span><code>${esc(bench.symbol)}</code>${bench.exchange ? ' · ' + esc(bench.exchange) : ''}${currencyNote} ${confidence}</span>
      </div>
    </div>
    <div class="benchmark-price">
      <strong>${money(bench.latest)}</strong>
      <span>latest close · ${esc(dateLong(bench.latest_date))} (EUR)</span>
    </div>
  </div>`;

  const pRisk = stats.portfolio || {};
  const bRisk = stats.benchmark || {};
  const cards = [
    {
      label: `${scopeLabel} · ${PERIOD_LABEL[c.period] || c.period}`,
      value: pct(row.portfolio), cls: signClassPlain(row.portfolio),
      sub: `annualised ${pct(pRisk.cagr)}`,
    },
    {
      label: `Benchmark · ${PERIOD_LABEL[c.period] || c.period}`,
      value: pct(row.benchmark), cls: signClassPlain(row.benchmark),
      sub: `annualised ${pct(bRisk.cagr)}`,
    },
    {
      label: 'Difference',
      value: pct(row.diff), cls: signClassPlain(row.diff),
      sub: isNum(row.diff) ? (row.diff >= 0 ? `${scopeLabel} outperformed` : `${scopeLabel} underperformed`) : 'not enough data',
    },
    {
      label: 'Correlation · Beta',
      value: isNum(stats.correlation) ? ratio(stats.correlation) : '—',
      cls: '', sub: `beta ${ratio(stats.beta)} · ${(c.series && c.series.dates ? c.series.dates.length : 0)} observations`,
    },
  ];
  $('#compareCards').innerHTML = cards.map((k) =>
    `<div class="kpi"><div class="kpi-label">${esc(k.label)}</div><div class="kpi-value ${k.cls}">${k.value}</div><div class="kpi-sub">${esc(k.sub)}</div></div>`
  ).join('');

  const series = c.series || { dates: [], portfolio: [], benchmark: [] };
  const components = Array.isArray(series.components) ? series.components : [];
  const hasComponents = components.length > 1;
  const chartTitle = $('#compareChartTitle');
  if (chartTitle) {
    chartTitle.textContent = hasComponents
      ? `${scopeLabel}: components and SUM vs benchmark`
      : `${scopeLabel} vs benchmark`;
  }
  const sub = $('#compareChartSub');
  if (sub) sub.textContent = `${scopeLabel} indexed to 100 at ${dateLong(c.start)} · compared through ${dateLong(c.end)} · both in EUR${row.partial ? ' · partial history' : ''}.`;

  const labels = series.dates || [];
  const portfolioValues = series.portfolio || [];
  const benchValues = series.benchmark || [];
  if (labels.length) {
    const datasets = [];
    if (hasComponents) {
      components.forEach((component) => {
        datasets.push({
          label: component.label,
          data: component.values,
          color: BUCKET_COLORS[component.key.toUpperCase()] || COLORS.violet,
          fill: false,
          width: 2,
        });
      });
      datasets.push({ label: `SUM (${scopeLabel})`, data: portfolioValues, color: COLORS.slateDark, fill: false, width: 3 });
    } else {
      datasets.push({
        label: scopeLabel === 'Portfolio' ? 'Portfolio (TWR)' : `${scopeLabel} (TWR)`,
        data: portfolioValues,
        color: COLORS.accent,
        fill: false,
      });
    }
    datasets.push({
      label: bench.name || 'Benchmark',
      data: benchValues,
      color: COLORS.slate,
      fill: false,
      dashed: hasComponents,
    });
    lineChart('compareChart', labels, datasets, {
      legend: true,
      titleFormat: (raw) => dateLong(raw),
      valueFormat: (v) => Number(v).toFixed(2),
      tickFormat: (v) => Number(v).toFixed(0),
      maxTicks: 8,
    });
  } else {
    destroyChart('compareChart');
  }

  const periodRows = PERIODS.map((key) => {
    const p = (c.periods || {})[key] || {};
    const diff = p.diff;
    return `<tr${key === c.period ? ' style="background:#f8f9ff"' : ''}>
      <td><strong>${esc(PERIOD_LABEL[key] || key)}</strong>${p.partial ? ' <span class="badge amber sm">partial</span>' : ''}</td>
      <td class="right num ${signClass(p.portfolio)}">${pct(p.portfolio)}</td>
      <td class="right num ${signClass(p.benchmark)}">${pct(p.benchmark)}</td>
      <td class="right num"><span class="badge ${signClassPlain(diff)} sm">${pct(diff)}</span></td>
    </tr>`;
  }).join('');
  $('#comparePeriodTable').innerHTML = `<table class="data">
    <thead><tr><th>Period</th><th class="right">${esc(scopeLabel)}</th><th class="right">Benchmark</th><th class="right">Difference</th></tr></thead>
    <tbody>${periodRows}</tbody></table>`;

  const riskRow = (label, a, b, rel = '—', fmt = pct) => `<tr>
    <td>${esc(label)}</td>
    <td class="right num ${typeof a === 'number' ? signClass(a) : ''}">${fmt(a)}</td>
    <td class="right num ${typeof b === 'number' ? signClass(b) : ''}">${fmt(b)}</td>
    <td class="right num">${rel}</td>
  </tr>`;
  const riskRows = [
    riskRow('Annualised return', pRisk.cagr, bRisk.cagr),
    riskRow('Volatility', pRisk.volatility, bRisk.volatility, '—', (v) => (isNum(v) ? pctPlain(v) : '—')),
    riskRow('Sharpe ratio', pRisk.sharpe, bRisk.sharpe, '—', (v) => ratio(v)),
    riskRow('Max drawdown', pRisk.max_drawdown, bRisk.max_drawdown, '—', (v) => (isNum(v) ? pctPlain(v) : '—')),
    riskRow('Beta', null, null, ratio(stats.beta)),
    riskRow('Correlation', null, null, ratio(stats.correlation)),
    riskRow('Tracking error', null, null, isNum(stats.tracking_error) ? pctPlain(stats.tracking_error) : '—'),
    riskRow('Information ratio', null, null, ratio(stats.information_ratio)),
  ].join('');
  $('#compareRiskTable').innerHTML = `<table class="data">
    <thead><tr><th>Metric</th><th class="right">${esc(scopeLabel)}</th><th class="right">Benchmark</th><th class="right">Relative</th></tr></thead>
    <tbody>${riskRows}</tbody></table>`;

  const annual = c.annual_returns || [];
  if (annual.length) {
    const yearLabels = annual.map((r) => String(r.year));
    const pData = annual.map((r) => (isNum(r.portfolio) ? r.portfolio * 100 : null));
    const bData = annual.map((r) => (isNum(r.benchmark) ? r.benchmark * 100 : null));
    barChart('compareAnnualChart', yearLabels, [
      { label: scopeLabel, data: pData, colors: pData.map((v) => (isNum(v) && v < 0 ? '#f87171' : COLORS.accent)) },
      { label: bench.name || 'Benchmark', data: bData, color: COLORS.slate },
    ], { legend: true, tickFormat: (v) => `${Number(v).toFixed(0)}%` });
  } else {
    destroyChart('compareAnnualChart');
  }
  renderWarnings('compareWarnings', c.warnings || []);
}

// ---------------------------------------------------------------------------
// Friends
// ---------------------------------------------------------------------------

function friendAvatar(name) {
  return `<div class="friend-avatar">${esc(initials(name))}</div>`;
}

function friendRow(person, actions) {
  return `<div class="friend-row" data-user-id="${esc(person.id)}">
    <div class="friend-person">
      ${friendAvatar(person.name)}
      <div>
        <strong>${esc(person.name)}</strong>
        <span>${esc(person.sub || '')}</span>
      </div>
    </div>
    <div class="friend-actions">${actions}</div>
  </div>`;
}

async function loadFriends() {
  const data = await api('/api/friends');
  state.friends = data;
  renderFriends();
  if (state.friendCompareId) {
    const friend = (data.friends || []).find((item) => Number(item.id) === Number(state.friendCompareId));
    if (friend) {
      state.friendCompareName = friend.name;
      await loadFriendCompare();
    } else {
      clearFriendCompare();
    }
  }
}

function compareMinutesLeft(expiresAt) {
  if (!isNum(expiresAt)) return null;
  const ms = expiresAt * 1000 - Date.now();
  if (ms <= 0) return 0;
  return Math.ceil(ms / 60000);
}

function friendCompareControls(person) {
  const status = person.compare_status || 'none';
  const id = esc(person.id);
  const name = esc(person.name || '');
  if (status === 'active') {
    const mins = compareMinutesLeft(person.compare_expires_at);
    if (mins > 0) {
      return `<span class="badge positive sm">Compare active${mins != null ? ` · ${mins} min left` : ''}</span>
        <button class="btn primary small" type="button" data-friend-action="compare" data-user-id="${id}" data-user-name="${name}">Compare</button>`;
    }
    return `<span class="badge neutral sm">Compare expired</span>
      <button class="btn primary small" type="button" data-compare-action="request" data-user-id="${id}">Request again</button>`;
  }
  if (status === 'pending_outgoing') {
    return `<span class="badge amber sm">Compare requested</span>
      <button class="btn ghost small" type="button" data-compare-action="cancel" data-user-id="${id}">Cancel</button>`;
  }
  if (status === 'pending_incoming') {
    return `<span class="badge amber sm">Wants to compare</span>
      <button class="btn primary small" type="button" data-compare-action="accept" data-user-id="${id}">Accept</button>
      <button class="btn ghost small" type="button" data-compare-action="decline" data-user-id="${id}">Decline</button>`;
  }
  if (status === 'expired') {
    return `<span class="badge neutral sm">Compare expired</span>
      <button class="btn primary small" type="button" data-compare-action="request" data-user-id="${id}">Request again</button>`;
  }
  return `<button class="btn primary small" type="button" data-compare-action="request" data-user-id="${id}">Request compare</button>`;
}

function renderFriends() {
  const data = state.friends || {
    friends: [], incoming: [], outgoing: [], compare_incoming: [], compare_outgoing: [], users: [],
  };
  const notice = $('#friendsNotice');
  if (notice) {
    const messages = [];
    const friendCount = (data.incoming || []).length;
    const compareCount = (data.compare_incoming || []).length;
    if (friendCount) messages.push(`${friendCount} friend request${friendCount === 1 ? '' : 's'}`);
    if (compareCount) messages.push(`${compareCount} comparison request${compareCount === 1 ? '' : 's'}`);
    notice.innerHTML = messages.length
      ? `<div class="banner"><span>You have pending ${messages.join(' and ')}.</span></div>`
      : '';
  }

  const incoming = data.incoming || [];
  const incomingBox = $('#friendsIncoming');
  if (incomingBox) {
    incomingBox.innerHTML = incoming.length
      ? `<h3 class="friends-section-title">Friend requests</h3>
        <div class="friends-list">${incoming.map((person) => friendRow(
          { ...person, sub: `Sent ${timeAgo(person.created_at)}` },
          `<button class="btn primary small" type="button" data-friend-action="accept" data-user-id="${esc(person.id)}">Accept</button>
           <button class="btn ghost small" type="button" data-friend-action="decline" data-user-id="${esc(person.id)}">Decline</button>`
        )).join('')}</div>`
      : '';
  }

  const compareIncoming = data.compare_incoming || [];
  const compareBox = $('#friendsCompareRequests');
  if (compareBox) {
    compareBox.innerHTML = compareIncoming.length
      ? `<h3 class="friends-section-title">Comparison requests</h3>
        <div class="friends-list">${compareIncoming.map((person) => friendRow(
          { ...person, sub: `Wants to compare · sent ${timeAgo(person.created_at)}` },
          `<button class="btn primary small" type="button" data-compare-action="accept" data-user-id="${esc(person.user_id)}">Accept · 15 min</button>
           <button class="btn ghost small" type="button" data-compare-action="decline" data-user-id="${esc(person.user_id)}">Decline</button>`
        )).join('')}</div>`
      : '';
  }

  const friends = data.friends || [];
  const list = $('#friendsList');
  if (list) {
    list.innerHTML = friends.length
      ? friends.map((person) => friendRow(
          { ...person, sub: `Friends since ${dateLong(person.since)}` },
          `${friendCompareControls(person)}
           <button class="btn ghost small" type="button" data-friend-action="remove" data-user-id="${esc(person.id)}">Remove</button>`
        )).join('')
      : '<div class="placeholder">No friends yet. Send a request to another user below.</div>';
  }
  renderFriendsDirectory();
}

function renderFriendsDirectory() {
  const data = state.friends || { users: [] };
  const container = $('#friendsDirectory');
  if (!container) return;
  const query = String(state.friendsSearch || '').trim().toLowerCase();
  const users = (data.users || []).filter((person) => !query || person.name.toLowerCase().includes(query));
  if (!users.length) {
    container.innerHTML = `<div class="placeholder">${query ? 'No users match this search.' : 'No other users found.'}</div>`;
    return;
  }
  container.innerHTML = users.map((person) => {
    const rel = person.relationship || 'none';
    let actions = '';
    if (rel === 'friends') {
      actions = `<span class="badge positive">Friends</span> ${friendCompareControls(person)}`;
    } else if (rel === 'pending_outgoing') {
      actions = `<span class="badge amber">Requested</span>
        <button class="btn ghost small" type="button" data-friend-action="remove" data-user-id="${esc(person.id)}">Cancel</button>`;
    } else if (rel === 'pending_incoming') {
      actions = `<button class="btn primary small" type="button" data-friend-action="accept" data-user-id="${esc(person.id)}">Accept</button>
        <button class="btn ghost small" type="button" data-friend-action="decline" data-user-id="${esc(person.id)}">Decline</button>`;
    } else {
      actions = `<button class="btn primary small" type="button" data-friend-action="request" data-user-id="${esc(person.id)}">Add friend</button>`;
    }
    return friendRow(person, actions);
  }).join('');
}

async function compareAction(action, userId) {
  const paths = {
    request: '/api/friends/compare/request',
    accept: '/api/friends/compare/accept',
    decline: '/api/friends/compare/decline',
    cancel: '/api/friends/compare/cancel',
  };
  const path = paths[action];
  if (!path) return;
  try {
    const data = await api(path, { method: 'POST', body: { user_id: Number(userId) } });
    state.friends = data;
    renderFriends();
    const messages = {
      request: data.status === 'accepted'
        ? 'Comparison accepted · 15 min access'
        : 'Comparison request sent',
      accept: 'Comparison accepted · 15 min access',
      decline: 'Comparison request declined',
      cancel: 'Comparison request cancelled',
    };
    toast(messages[action] || 'Updated comparison requests');
  } catch (err) {
    toast(err.message, true);
  }
}

function startFriendsPolling() {
  if (state.friendsPolling) return;
  state.friendsPolling = setInterval(async () => {
    if (state.route !== 'friends') { stopFriendsPolling(); return; }
    try {
      const data = await api('/api/friends');
      state.friends = data;
      renderFriends();
      if (state.friendCompareId) {
        const friend = (data.friends || []).find((item) => Number(item.id) === Number(state.friendCompareId));
        if (!friend || friend.compare_status !== 'active') {
          clearFriendCompare();
          toast('Comparison access expired. Request again to continue.', true);
        }
      }
    } catch (_) { /* keep polling silently */ }
  }, 5000);
}

function stopFriendsPolling() {
  if (state.friendsPolling) {
    clearInterval(state.friendsPolling);
    state.friendsPolling = null;
  }
}

async function friendAction(action, userId) {
  const paths = {
    request: '/api/friends/request',
    accept: '/api/friends/accept',
    decline: '/api/friends/decline',
    remove: '/api/friends/remove',
  };
  const path = paths[action];
  if (!path) return;
  try {
    const data = await api(path, { method: 'POST', body: { user_id: Number(userId) } });
    state.friends = data;
    if (action === 'remove' && Number(state.friendCompareId) === Number(userId)) {
      clearFriendCompare();
    }
    renderFriends();
    const messages = {
      request: data.status === 'accepted' ? 'Friend request accepted' : 'Friend request sent',
      accept: 'Friend added',
      decline: 'Friend request declined',
      remove: 'Updated friends',
    };
    toast(messages[action] || 'Friends updated');
  } catch (err) {
    toast(err.message, true);
  }
}

function clearFriendCompare() {
  state.friendCompareId = null;
  state.friendCompareName = '';
  state.friendCompare = null;
  state.friendCompareExpiresAt = null;
  state.friendCompareRequest += 1;
  if (state.friendCompareTimer) {
    clearTimeout(state.friendCompareTimer);
    state.friendCompareTimer = null;
  }
  const section = $('#friendCompareSection');
  if (section) section.hidden = true;
  destroyChart('friendCompareChart');
  destroyChart('friendCompareAnnualChart');
}

function scheduleFriendCompareExpiry(expiresAt) {
  if (state.friendCompareTimer) {
    clearTimeout(state.friendCompareTimer);
    state.friendCompareTimer = null;
  }
  if (!isNum(expiresAt)) return;
  const ms = expiresAt * 1000 - Date.now();
  if (ms <= 0) return;
  state.friendCompareTimer = setTimeout(() => {
    if (!state.friendCompareId) return;
    clearFriendCompare();
    toast('Comparison access expired after 15 minutes. Request again to continue.', true);
    loadFriends().catch(() => {});
  }, Math.min(ms + 100, 2147483647));
}

function openFriendCompare(friendId, friendName) {
  state.friendCompareId = Number(friendId);
  state.friendCompareName = friendName || 'Friend';
  const section = $('#friendCompareSection');
  const heading = $('#friendCompareHeading');
  const content = $('#friendCompareContent');
  const empty = $('#friendCompareEmpty');
  if (heading) heading.textContent = `Compare with ${state.friendCompareName}`;
  if (content) content.hidden = true;
  if (empty) empty.hidden = true;
  if (section) {
    section.hidden = false;
    section.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
  syncFriendScopeChecks();
  loadFriendCompare();
}

function syncFriendScopeChecks() {
  const own = new Set(normalizeCompareScopes(state.friendCompareOwnScopes));
  const friend = new Set(normalizeCompareScopes(state.friendCompareFriendScopes));
  $$('#friendOwnScopes input[type="checkbox"]').forEach((input) => { input.checked = own.has(input.value); });
  $$('#friendScopes input[type="checkbox"]').forEach((input) => { input.checked = friend.has(input.value); });
  state.friendCompareOwnScopes = ['cto', 'pea', 'btc'].filter((key) => own.has(key));
  state.friendCompareFriendScopes = ['cto', 'pea', 'btc'].filter((key) => friend.has(key));
}

function friendScopeParam(scopes) {
  const selected = normalizeCompareScopes(scopes);
  return selected.length === 3 ? 'all' : selected.join(',');
}

async function loadFriendCompare() {
  if (!state.friendCompareId) return;
  const ownScopes = normalizeCompareScopes(state.friendCompareOwnScopes);
  const friendScopes = normalizeCompareScopes(state.friendCompareFriendScopes);
  state.friendCompareOwnScopes = ownScopes;
  state.friendCompareFriendScopes = friendScopes;
  const request = ++state.friendCompareRequest;
  const info = $('#friendCompareInfo');
  const empty = $('#friendCompareEmpty');
  const content = $('#friendCompareContent');
  if (info) info.innerHTML = '<span class="muted">Comparing portfolios…</span>';
  if ($('#friendCompareHeading')) $('#friendCompareHeading').textContent = `Compare with ${state.friendCompareName || 'friend'}`;
  try {
    const data = await api(`/api/friends/compare?friend_id=${encodeURIComponent(state.friendCompareId)}&period=${encodeURIComponent(state.friendComparePeriod)}&scope=${encodeURIComponent(friendScopeParam(ownScopes))}&friend_scope=${encodeURIComponent(friendScopeParam(friendScopes))}`);
    if (request !== state.friendCompareRequest) return;
    if (data.empty) {
      state.friendCompare = null;
      if (content) content.hidden = true;
      if (empty) empty.hidden = false;
      if (info) info.innerHTML = `<span class="badge amber">${esc(data.error || 'No portfolio history to compare.')}</span>`;
      return;
    }
    state.friendCompare = data;
    state.friendCompareExpiresAt = isNum(data.expires_at) ? data.expires_at : null;
    scheduleFriendCompareExpiry(state.friendCompareExpiresAt);
    if (empty) empty.hidden = true;
    if (content) content.hidden = false;
    if (info) {
      info.innerHTML = isNum(data.expires_at)
        ? `<span class="muted">Comparison access active until ${esc(new Date(data.expires_at * 1000).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }))} (15 min window).</span>`
        : '';
    }
    renderFriendCompare(data);
  } catch (err) {
    if (request !== state.friendCompareRequest) return;
    state.friendCompare = null;
    if (content) content.hidden = true;
    if (empty) empty.hidden = false;
    if (info) info.innerHTML = `<span class="badge negative">${esc(err.message)}</span>`;
    toast(err.message, true);
  }
}

function renderFriendCompare(c) {
  const friend = c.friend || {};
  const friendName = friend.name || state.friendCompareName || 'Friend';
  const stats = c.stats || {};
  const row = (c.periods || {})[c.period] || {};
  const ownLabel = c.scope_label || 'Your portfolio';
  const friendLabel = c.friend_scope_label || friendName;
  const friendHeader = $('#friendCompareHeader');
  if (friendHeader) {
    friendHeader.innerHTML = `<div class="benchmark-head">
      <div class="benchmark-title">
        <div class="benchmark-logo">${esc(initials(friendName))}</div>
        <div>
          <strong>You vs ${esc(friendName)}</strong>
          <span>You: ${esc(ownLabel)} · ${esc(friendName)}: ${esc(friendLabel)}</span>
        </div>
      </div>
      <div class="benchmark-price">
        <strong>${esc(PERIOD_LABEL[c.period] || c.period)}</strong>
        <span>${esc(dateLong(c.start))} → ${esc(dateLong(c.end))}${row.partial ? ' · partial history' : ''}</span>
      </div>
    </div>`;
  }

  const ownRisk = stats.own || {};
  const friendRisk = stats.friend || {};
  const cards = [
    {
      label: `You · ${ownLabel} · ${PERIOD_LABEL[c.period] || c.period}`,
      value: pct(row.own), cls: signClassPlain(row.own),
      sub: `annualised ${pct(ownRisk.cagr)}`,
    },
    {
      label: `${friendName} · ${friendLabel} · ${PERIOD_LABEL[c.period] || c.period}`,
      value: pct(row.friend), cls: signClassPlain(row.friend),
      sub: `annualised ${pct(friendRisk.cagr)}`,
    },
    {
      label: 'Difference',
      value: pct(row.diff), cls: signClassPlain(row.diff),
      sub: isNum(row.diff) ? (row.diff >= 0 ? 'You outperformed' : `${friendName} outperformed`) : 'not enough data',
    },
    {
      label: 'Correlation · Beta',
      value: isNum(stats.correlation) ? ratio(stats.correlation) : '—',
      cls: '', sub: `beta ${ratio(stats.beta)} · ${(c.series && c.series.dates ? c.series.dates.length : 0)} observations`,
    },
  ];
  const cardsNode = $('#friendCompareCards');
  if (cardsNode) {
    cardsNode.innerHTML = cards.map((k) =>
      `<div class="kpi"><div class="kpi-label">${esc(k.label)}</div><div class="kpi-value ${k.cls}">${k.value}</div><div class="kpi-sub">${esc(k.sub)}</div></div>`
    ).join('');
  }

  const series = c.series || { dates: [], own: [], friend: [] };
  const labels = series.dates || [];
  const title = $('#friendCompareChartTitle');
  if (title) title.textContent = `${ownLabel} vs ${friendLabel}`;
  const sub = $('#friendCompareChartSub');
  if (sub) sub.textContent = `Indexed to 100 at ${dateLong(c.start)} · compared through ${dateLong(c.end)} · both in EUR${row.partial ? ' · partial history' : ''}.`;
  if (labels.length) {
    lineChart('friendCompareChart', labels, [
      { label: `You (${ownLabel})`, data: series.own || [], color: COLORS.accent, fill: false, width: 2.5 },
      { label: `${friendName} (${friendLabel})`, data: series.friend || [], color: COLORS.green, fill: false, width: 2.5, dashed: true },
    ], {
      legend: true,
      titleFormat: (raw) => dateLong(raw),
      valueFormat: (v) => Number(v).toFixed(2),
      tickFormat: (v) => Number(v).toFixed(0),
      maxTicks: 8,
    });
  } else {
    destroyChart('friendCompareChart');
  }

  const periodRows = PERIODS.map((key) => {
    const p = (c.periods || {})[key] || {};
    return `<tr${key === c.period ? ' style="background:#f8f9ff"' : ''}>
      <td><strong>${esc(PERIOD_LABEL[key] || key)}</strong>${p.partial ? ' <span class="badge amber sm">partial</span>' : ''}</td>
      <td class="right num ${signClass(p.own)}">${pct(p.own)}</td>
      <td class="right num ${signClass(p.friend)}">${pct(p.friend)}</td>
      <td class="right num"><span class="badge ${signClassPlain(p.diff)} sm">${pct(p.diff)}</span></td>
    </tr>`;
  }).join('');
  const periodTable = $('#friendComparePeriodTable');
  if (periodTable) {
    periodTable.innerHTML = `<table class="data">
      <thead><tr><th>Period</th><th class="right">You</th><th class="right">${esc(friendName)}</th><th class="right">Difference</th></tr></thead>
      <tbody>${periodRows}</tbody></table>`;
  }

  const riskRow = (label, a, b, rel = '—', fmt = pct) => `<tr>
    <td>${esc(label)}</td>
    <td class="right num ${typeof a === 'number' ? signClass(a) : ''}">${fmt(a)}</td>
    <td class="right num ${typeof b === 'number' ? signClass(b) : ''}">${fmt(b)}</td>
    <td class="right num">${rel}</td>
  </tr>`;
  const riskRows = [
    riskRow('Annualised return', ownRisk.cagr, friendRisk.cagr),
    riskRow('Volatility', ownRisk.volatility, friendRisk.volatility, '—', (v) => (isNum(v) ? pctPlain(v) : '—')),
    riskRow('Sharpe ratio', ownRisk.sharpe, friendRisk.sharpe, '—', (v) => ratio(v)),
    riskRow('Max drawdown', ownRisk.max_drawdown, friendRisk.max_drawdown, '—', (v) => (isNum(v) ? pctPlain(v) : '—')),
    riskRow('Beta', null, null, ratio(stats.beta)),
    riskRow('Correlation', null, null, ratio(stats.correlation)),
    riskRow('Tracking error', null, null, isNum(stats.tracking_error) ? pctPlain(stats.tracking_error) : '—'),
    riskRow('Information ratio', null, null, ratio(stats.information_ratio)),
  ].join('');
  const riskTable = $('#friendCompareRiskTable');
  if (riskTable) {
    riskTable.innerHTML = `<table class="data">
      <thead><tr><th>Metric</th><th class="right">You</th><th class="right">${esc(friendName)}</th><th class="right">Relative</th></tr></thead>
      <tbody>${riskRows}</tbody></table>`;
  }

  const annual = c.annual_returns || [];
  if (annual.length) {
    const yearLabels = annual.map((r) => String(r.year));
    const ownData = annual.map((r) => (isNum(r.own) ? r.own * 100 : null));
    const friendData = annual.map((r) => (isNum(r.friend) ? r.friend * 100 : null));
    barChart('friendCompareAnnualChart', yearLabels, [
      { label: 'You', data: ownData, colors: ownData.map((v) => (isNum(v) && v < 0 ? '#f87171' : COLORS.accent)) },
      { label: friendName, data: friendData, color: COLORS.green },
    ], { legend: true, tickFormat: (v) => `${Number(v).toFixed(0)}%` });
  } else {
    destroyChart('friendCompareAnnualChart');
  }
  renderWarnings('friendCompareWarnings', c.warnings || []);
}

// ---------------------------------------------------------------------------
// Holdings
// ---------------------------------------------------------------------------

function formatShares(value) {
  if (!isNum(value)) return '—';
  return new Intl.NumberFormat('en-IE', { maximumFractionDigits: 6 }).format(value);
}

function holdingsRowHtml(r, detailed = true) {
  const avatar = bucketClass(r.bucket);
  const priceSub = r.currency && r.currency !== 'EUR' && isNum(r.price_native)
    ? `<span class="ticker-tag">${number(r.price_native, 2)} ${esc(r.currency)}</span>` : '';
  const staleBadge = r.stale ? ' <span class="badge amber sm" title="No market price — last transaction price used">no price</span>' : '';
  const statusBadge = r.status === 'low_confidence' ? ' <span class="badge amber sm" title="Low-confidence ticker mapping">?</span>' : r.status === 'unresolved' ? ' <span class="badge negative sm" title="Unresolved instrument">!</span>' : '';
  const pnlCls = signClassPlain(r.pnl);
  return `<tr class="${r.stale ? 'row-warning' : ''}">
    <td><div class="asset-cell">
      <div class="asset-avatar ${avatar}">${esc(initials(r.name))}</div>
      <div><strong>${esc(r.name)}${statusBadge}</strong><span>${esc(r.symbol)}${r.yahoo_symbol ? ' · ' + esc(r.yahoo_symbol) : ''}</span></div>
    </div></td>
    <td><span class="badge ${r.bucket === 'PEA' ? 'positive' : r.bucket === 'BTC' ? 'amber' : 'blue'} sm">${esc(r.bucket)}</span></td>
    <td class="right num">${formatShares(r.shares)}</td>
    ${detailed ? `<td class="right num">${money(r.average_cost)}</td>` : ''}
    <td class="right num">${money(r.price_eur)}${staleBadge}<br>${priceSub}</td>
    <td class="right num"><strong>${money(r.market_value)}</strong></td>
    <td class="right num">${isNum(r.weight) ? pctPlain(r.weight, 1) : '—'}</td>
    <td class="right num"><span class="badge ${pnlCls} sm">${signedMoney(r.pnl)}${isNum(r.pnl_pct) ? ' · ' + pct(r.pnl_pct) : ''}</span></td>
    ${detailed ? `<td class="right num ${signClass(r.day_change)}">${pct(r.day_change)}</td>` : ''}
  </tr>`;
}

function advancedTradeRowHtml(tx) {
  const currencies = ['EUR', 'USD', 'JPY'];
  const currency = currencies.includes(tx.price_currency) ? tx.price_currency : 'EUR';
  const type = tx.type || 'BUY';
  const types = type === 'FREE_RECEIPT' ? [type] : ['BUY', 'SELL'];
  if (!types.includes(type)) types.push(type);
  const typeLabel = code => ({BUY: 'Buy', SELL: 'Sell', FREE_RECEIPT: 'Incoming share transfer'})[code] || code;
  return `<tr data-id="${esc(tx.id)}">
    <td><input aria-label="Date (YYYY-MM-DD)" name="date" type="date" value="${esc(tx.date)}" required></td>
    <td><select aria-label="Type" name="type">${types.map(code =>
      `<option value="${esc(code)}" ${code === type ? 'selected' : ''}>${esc(typeLabel(code))}</option>`).join('')}</select></td>
    <td><input aria-label="Shares" name="shares" type="number" min="0" step="any" value="${esc(tx.shares)}" required></td>
    <td><input aria-label="Price" name="price" type="number" min="0" step="any" value="${esc(tx.price)}" required></td>
    <td><select aria-label="Price currency" name="price_currency">${currencies.map(code =>
      `<option ${code === currency ? 'selected' : ''}>${code}</option>`).join('')}</select></td>
    <td><input aria-label="Fee" name="fee" type="number" min="0" step="any" value="${esc(Math.abs(Number(tx.fee) || 0))}"></td>
    <td><input aria-label="Tax" name="tax" type="number" min="0" step="any" value="${esc(Math.abs(Number(tx.tax) || 0))}"></td>
    <td><input aria-label="Description" name="description" type="text" value="${esc(tx.description || '')}"></td>
    <td><span class="change-label"></span> <button class="btn ghost small" type="button" data-trade-action="remove">Remove</button></td>
  </tr>`;
}

function advancedNewTradeRowHtml(holding) {
  const currencies = ['EUR', 'USD', 'JPY'];
  const currency = currencies.includes(holding.currency) ? holding.currency : 'EUR';
  const now = new Date();
  const today = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  return `<tr class="advanced-trade-new">
    <td><input aria-label="New date (YYYY-MM-DD)" name="date" type="date" value="${today}" required></td>
    <td><select aria-label="New type" name="type"><option value="BUY">Buy</option><option value="SELL">Sell</option></select></td>
    <td><input aria-label="New shares" name="shares" type="number" min="0" step="any" placeholder="10" required></td>
    <td><input aria-label="New price" name="price" type="number" min="0" step="any" placeholder="100" required></td>
    <td><select aria-label="New price currency" name="price_currency">${currencies.map(code =>
      `<option ${code === currency ? 'selected' : ''}>${code}</option>`).join('')}</select></td>
    <td><input aria-label="New fee" name="fee" type="number" min="0" step="any" placeholder="0"></td>
    <td><input aria-label="New tax" name="tax" type="number" min="0" step="any" placeholder="0"></td>
    <td><input aria-label="New description" name="description" type="text" placeholder="Optional"></td>
    <td><button class="btn primary small" type="button" data-trade-action="remove">Remove</button> <span class="change-label">Added</span></td>
  </tr>`;
}

function readAdvancedTradeRow(row, holding, includeId) {
  const value = name => {
    const field = row.querySelector(`[name="${name}"]`);
    return field ? field.value.trim() : '';
  };
  const payload = {
    bucket: holding.bucket,
    symbol: holding.symbol,
    date: value('date'),
    type: value('type'),
    shares: value('shares'),
    price: value('price'),
    price_currency: value('price_currency'),
    fee: value('fee') || '0',
    tax: value('tax') || '0',
    description: value('description'),
  };
  if (includeId) payload.id = row.dataset.id;
  return payload;
}

async function mountAdvancedHoldingEditor(cell, holding) {
  cell.innerHTML = '<div class="advanced-trade-editor"><div class="placeholder">Loading dated trades…</div></div>';
  try {
    const data = await api(`/api/holdings/transactions?bucket=${encodeURIComponent(holding.bucket)}&symbol=${encodeURIComponent(holding.symbol)}`);
    if (!cell.isConnected) return;
    const trades = data.transactions || [];
    cell.innerHTML = `<div class="advanced-trade-editor">
      <div class="advanced-trade-head">
        <div><strong>Advanced edit · ${esc(holding.name)} (${esc(holding.symbol)}) · ${esc(holding.bucket)}</strong>
        <div class="muted">For incoming transfers, enter the effective date, shares and per-share transfer value. Leave price at zero if unknown. Compare uses the updated history.</div></div>
        <button type="button" class="btn ghost small" data-trade-action="close">Cancel</button>
      </div>
      <div class="table-wrap"><table class="data advanced-trade-table">
        <thead><tr>
          <th>Date (YYYY-MM-DD)</th><th>Type</th><th class="right">Shares</th><th class="right">Price</th>
          <th>Currency</th><th class="right">Fee</th><th class="right">Tax</th><th>Description</th><th>Actions</th>
        </tr></thead>
        <tbody>${trades.map(advancedTradeRowHtml).join('')}</tbody>
      </table></div>
      <div class="row-actions"><button type="button" class="btn ghost small" data-trade-action="add">Add line</button>
        <button type="button" class="btn primary small" data-trade-action="save" disabled>Save changes</button>
        <span aria-live="polite" class="muted" data-count></span></div>
    </div>`;
    const root = cell.firstElementChild;
    root.dataset.symbol = holding.symbol;
    root.dataset.bucket = holding.bucket;
    const tbody = root.querySelector('tbody');
    const baseline = new Map(Array.from(tbody.rows, row =>
      [row.dataset.id, JSON.stringify(readAdvancedTradeRow(row, holding, true))]));
    const save = root.querySelector('[data-trade-action="save"]');
    let pending = [];
    function review() {
      pending = [];
      for (const row of tbody.rows) {
        const id = row.dataset.id;
        const values = readAdvancedTradeRow(row, holding, Boolean(id));
        let action = '';
        if (row.dataset.removed) action = 'delete';
        else if (!id) action = 'add';
        else if (JSON.stringify(values) !== baseline.get(id)) action = 'update';
        row.dataset.change = action;
        row.querySelector('.change-label').textContent = {add: 'Added', update: 'Modified', delete: 'Removed'}[action] || '';
        if (action) pending.push(action === 'delete' ? {action, id} : {...values, action});
      }
      save.disabled = !pending.length;
      root.dataset.dirty = pending.length ? 'yes' : '';
      root.querySelector('[data-count]').textContent = `${pending.length} pending`;
    }
    root.addEventListener('input', review);
    root.addEventListener('change', review);
    root.addEventListener('click', async event => {
      const button = event.target.closest('[data-trade-action]');
      if (!button || root.inert) return;
      switch (button.dataset.tradeAction) {
        case 'close':
          if (!pending.length || window.confirm('Discard pending changes?')) cell.closest('tr').remove();
          return;
        case 'add':
          tbody.insertAdjacentHTML('beforeend', advancedNewTradeRowHtml(holding));
          tbody.lastElementChild.querySelector('input').focus();
          break;
        case 'remove': {
          const row = button.closest('tr');
          if (!row.dataset.id) row.remove();
          else {
            const removed = !row.dataset.removed;
            row.dataset.removed = removed ? 'yes' : '';
            row.querySelectorAll('input, select').forEach(field => { field.disabled = removed; });
            button.textContent = removed ? 'Undo' : 'Remove';
          }
          break;
        }
        case 'save':
          if (!pending.length) return;
          root.inert = true;
          try {
            await api('/api/holdings/transactions/batch', {method: 'POST', body: {
              bucket: holding.bucket, symbol: holding.symbol, original: trades, changes: pending,
            }});
          } catch (err) {
            toast(err.message, true);
            root.inert = false;
            return;
          }
          cell.closest('tr').remove();
          state.summary = null;
          state.compare = null;
          state.reopenAdvanced = {bucket: holding.bucket, symbol: holding.symbol};
          toast('Holding history saved');
          await loadHoldings().catch(err => toast(err.message, true));
          return;
      }
      review();
    });
  } catch (err) {
    if (cell.isConnected) {
      cell.innerHTML = `<div class="advanced-trade-editor"><div class="muted">Could not load trades: ${esc(err.message)}</div></div>`;
    }
    toast(err.message, true);
  }
}

async function loadHoldings() {
  const data = await api('/api/holdings');
  state.holdings = data.holdings || [];
  if (data.empty) {
    $('#holdingsSummary').innerHTML = '';
    $('#holdingsWarnings').innerHTML = '';
    $('#holdingsTable').innerHTML = '<div class="placeholder">No holdings yet. Import transactions first.</div>';
    return;
  }
  const buckets = data.buckets || {};
  $('#holdingsSummary').innerHTML = `
    <span class="summary-chip">Total value <strong>${money(data.cash + state.holdings.reduce((sum, r) => sum + (r.market_value || 0), 0))}</strong></span>
    <span class="summary-chip">Net invested <strong>${money(data.invested || 0)}</strong></span>
    <span class="summary-chip">Realised P&amp;L <strong>${signedMoney(data.realized || 0)}</strong></span>
    <span class="summary-chip">CTO <strong>${money(buckets.CTO)}</strong></span>
    <span class="summary-chip">PEA <strong>${money(buckets.PEA)}</strong></span>
    <span class="summary-chip">BTC <strong>${money(buckets.BTC)}</strong></span>
    <span class="summary-chip">Cash <strong>${money(data.cash)}</strong></span>`;
  renderWarnings('holdingsWarnings', data.warnings || []);
  renderHoldingsTable();
}

const columnNames = ['Asset', 'Bucket', 'Shares', 'Avg cost', 'Price', 'Value', 'Weight', 'Unrealised P&L', 'Day'];
const sortKeys = {0: 'name', 4: 'price_eur', 6: 'weight'};
let columnOrder = columnNames.map((_, i) => i);
let sortColumn = null, sortDirection = 1;
try {
  const saved = JSON.parse(localStorage.getItem('folio.columns'));
  if (Array.isArray(saved) && saved.length === columnOrder.length && columnOrder.every(i => saved.includes(i))) columnOrder = saved;
} catch (_) { /* Storage may be disabled. */ }

function renderColumnOrder() {
  const picker = $('#columnOrder');
  picker.innerHTML = columnOrder.map((i, pos) => `<span>${columnNames[i]}
    ${[-1, 1].map(step => `<button data-pos="${pos}" data-step="${step}" aria-label="Move ${columnNames[i]} ${step < 0 ? 'left' : 'right'}" ${columnOrder[pos + step] == null ? 'disabled' : ''}>${step < 0 ? '←' : '→'}</button>`).join('')}</span>`).join('');
  picker.onclick = event => {
    const button = event.target.closest('button');
    if (!button) return;
    const pos = Number(button.dataset.pos), next = pos + Number(button.dataset.step);
    [columnOrder[pos], columnOrder[next]] = [columnOrder[next], columnOrder[pos]];
    try { localStorage.setItem('folio.columns', JSON.stringify(columnOrder)); } catch (_) { /* Session only. */ }
    renderHoldingsTable();
    picker.querySelector(`button[data-pos="${next}"]:not(:disabled)`).focus();
  };
}

function renderHoldingsTable() {
  renderColumnOrder();
  const container = $('#holdingsTable');
  if (!container) return;
  const draft = container.querySelector('.advanced-trade-editor[data-dirty="yes"]');
  const draftRow = draft?.closest('tr.holding-editor');
  const bucket = state.holdingsBucket;
  const query = state.holdingsSearch.trim().toLowerCase();
  const rows = (state.holdings || []).filter((r) => {
    if (bucket !== 'ALL' && r.bucket !== bucket) return false;
    if (!query) return true;
    return [r.name, r.symbol, r.yahoo_symbol, r.bucket, r.asset_class].some((v) => String(v || '').toLowerCase().includes(query));
  });
  const draftHolding = draft && state.holdings.find(r => r.symbol === draft.dataset.symbol && r.bucket === draft.dataset.bucket);
  // Keep the active draft visible during filtering, sorting and background refreshes.
  if (draftHolding && !rows.includes(draftHolding)) rows.push(draftHolding);
  if (!rows.length) {
    container.innerHTML = '<div class="placeholder">No positions match this filter.</div>';
    return;
  }
  const key = sortKeys[sortColumn];
  if (key) rows.sort((a, b) => {
    if (key === 'name') return sortDirection * (a.name || a.symbol).localeCompare(b.name || b.symbol, undefined, {sensitivity: 'base'});
    if (!isNum(a[key]) || !isNum(b[key])) return Number(isNum(b[key])) - Number(isNum(a[key]));
    return sortDirection * (a[key] - b[key]);
  });
  const headers = columnOrder.map(i => {
    const active = i === sortColumn;
    const direction = sortDirection > 0 ? 'ascending' : 'descending';
    const arrow = active ? (sortDirection > 0 ? '↑' : '↓') : '↕';
    return `<th class="${i > 1 ? 'right' : ''}" ${active ? `aria-sort="${direction}"` : ''}>${sortKeys[i] ? `<button data-sort="${i}">${columnNames[i]} ${arrow}</button>` : columnNames[i]}</th>`;
  });
  container.innerHTML = `<table class="data">
    <thead><tr>${headers.join('')}<th>Action</th></tr></thead>
    <tbody>${rows.map((r) => holdingsRowHtml(r, true)).join('')}</tbody></table>`;
  for (const row of container.querySelectorAll('tbody tr')) {
    const cells = Array.from(row.cells);
    row.replaceChildren(...columnOrder.map(i => cells[i]));
    const holding = rows[row.sectionRowIndex];
    const action = row.insertCell();
    action.innerHTML = `<div class="row-actions"><button type="button" class="btn ghost small" data-action="edit">Edit</button><button type="button" class="btn ghost small" data-action="advanced">Advanced edit</button>${holding.manual ? '<span class="muted">· Web entry</span>' : ''}</div>`;
    const openEditor = kind => {
      const draft = container.querySelector('.advanced-trade-editor');
      if (draft?.inert || (draft?.dataset.dirty && !window.confirm('Discard pending changes?'))) return;
      container.querySelector('.holding-editor')?.remove();
      const editor = row.parentElement.insertRow(row.sectionRowIndex + 1);
      editor.className = 'holding-editor';
      const cell = editor.insertCell();
      cell.colSpan = row.cells.length;
      if (kind === 'advanced') {
        mountAdvancedHoldingEditor(cell, holding);
        return;
      }
      const currencies = ['EUR', 'USD', 'JPY'];
      const currency = currencies.includes(holding.currency) ? holding.currency : 'EUR';
      const fields = [['shares', 'Shares', holding.shares], ['average_cost', 'Average cost (EUR)', holding.average_cost],
        ['price', 'Price', currency === holding.currency ? holding.price_native : holding.price_eur]];
      cell.innerHTML = `<form class="row-actions wrap">${fields.map(([name, label, value]) =>
        `<label class="field">${label}<input type="number" min="0" step="any" required name="${name}" value="${esc(value)}"></label>`).join('')}
        <label class="field">Price currency<select name="price_currency">${currencies.map(code => `<option ${code === currency ? 'selected' : ''}>${code}</option>`).join('')}</select></label>
        <button class="btn primary" type="submit">Save</button><button class="btn ghost" type="button">Cancel</button></form>`;
      const form = cell.firstElementChild;
      form.querySelector('input').focus();
      form.querySelector('[type=button]').onclick = () => editor.remove();
      form.onsubmit = async event => {
        event.preventDefault();
        const save = form.querySelector('[type=submit]');
        if (save.disabled) return;
        save.disabled = true;
        try {
          const body = {...Object.fromEntries(new FormData(form)), symbol: holding.symbol, bucket: holding.bucket};
          await api('/api/holdings/edit', {method: 'POST', body});
          editor.remove();
          state.summary = null;
          toast('Holding saved as Web entry');
          await loadHoldings();
        } catch (err) { toast(err.message, true); }
        finally { save.disabled = false; }
      };
    };
    action.querySelector('[data-action="edit"]').onclick = () => openEditor('simple');
    action.querySelector('[data-action="advanced"]').onclick = () => openEditor('advanced');
  }
  if (draftHolding) container.querySelectorAll('tbody > tr')[rows.indexOf(draftHolding)].after(draftRow);
  if (state.reopenAdvanced) {
    const target = state.reopenAdvanced;
    state.reopenAdvanced = null;
    const index = rows.findIndex(r => r.bucket === target.bucket && r.symbol === target.symbol);
    const targetRow = index >= 0 ? container.querySelectorAll('tbody tr')[index] : null;
    targetRow?.querySelector('[data-action="advanced"]')?.click();
  }
  container.querySelector('thead').onclick = event => {
    const button = event.target.closest('[data-sort]');
    if (!button) return;
    const i = Number(button.dataset.sort);
    sortDirection = sortColumn === i ? -sortDirection : i === 0 ? 1 : -1;
    sortColumn = i;
    renderHoldingsTable();
    container.querySelector(`[data-sort="${i}"]`).focus();
  };
}

// ---------------------------------------------------------------------------
// Activity
// ---------------------------------------------------------------------------

async function ensureSummary() {
  if (!state.summary) {
    try {
      state.summary = await api('/api/summary');
      updateModePill();
    } catch (_) { /* noop */ }
  }
  return state.summary;
}

function fillSelect(select, values, current, allLabel, labelFn = null) {
  if (!select) return;
  select.innerHTML = `<option value="">${esc(allLabel)}</option>` +
    (values || []).map((v) => `<option value="${esc(v)}">${esc(labelFn ? labelFn(v) : String(v).replace(/_/g, ' '))}</option>`).join('');
  select.value = current || '';
}

function txTypeClass(type) {
  const t = String(type || '');
  if (['BUY', 'IPO_SUBSCRIPTION'].includes(t)) return 'buy';
  if (t === 'SELL') return 'sell';
  if (['DIVIDEND', 'INTEREST_PAYMENT', 'CUSTOMER_INPAYMENT', 'CUSTOMER_INBOUND', 'REFERRAL', 'BENEFITS_SAVEBACK'].includes(t) || t.startsWith('TRANSFER_IN') || t.startsWith('TRANSFER_INSTANT_IN')) return 'cash';
  if (t.includes('FEE') || t.includes('TAX')) return 'tax';
  return '';
}

const TX_TYPE_LABELS = {
  BUY: 'Buy',
  SELL: 'Sell',
  DIVIDEND: 'Dividend',
  INTEREST_PAYMENT: 'Interest',
  CUSTOMER_INPAYMENT: 'Deposit',
  CUSTOMER_INBOUND: 'Deposit',
  TRANSFER_OUT: 'Withdrawal',
  TRANSFER_INSTANT_OUTBOUND: 'Withdrawal',
};

function txTypeLabel(type) {
  const key = String(type || '');
  if (TX_TYPE_LABELS[key]) return TX_TYPE_LABELS[key];
  return key.toLowerCase().replace(/_/g, ' ').replace(/\b[a-z]/g, (ch) => ch.toUpperCase());
}

async function loadActivity() {
  const s = await ensureSummary();
  const income = (s && s.income) || {};
  $('#txSummary').innerHTML = [
    ['Net deposits', money((income.deposits || 0) + (income.withdrawals || 0))],
    ['Dividends', money(income.dividends || 0)],
    ['Interest', money(income.interest || 0)],
    ['Fees', signedMoney(income.fees || 0)],
    ['Taxes', signedMoney(income.taxes || 0)],
    ['Realised P&L', signedMoney(income.realized || 0)],
  ].map(([label, value]) => `<span class="summary-chip">${label} <strong>${value}</strong></span>`).join('');

  fillSelect($('#txAccount'), state.facets.accounts, state.tx.account, 'All accounts');
  fillSelect($('#txType'), state.facets.types, state.tx.type, 'All types', txTypeLabel);
  await loadTransactions();
}

async function loadTransactions() {
  const params = new URLSearchParams({
    limit: String(state.tx.limit), offset: String(state.tx.offset),
  });
  if (state.tx.account) params.set('account', state.tx.account);
  if (state.tx.type) params.set('type', state.tx.type);
  if (state.tx.q) params.set('q', state.tx.q);
  const data = await api('/api/transactions?' + params.toString());
  state.txTotal = data.total || 0;
  renderTransactions(data.rows || []);
}

function renderTransactions(rows) {
  const container = $('#txTable');
  if (!rows.length) {
    container.innerHTML = '<div class="placeholder">No transactions match these filters.</div>';
  } else {
    container.innerHTML = `<table class="data">
      <thead><tr>
        <th>Date</th><th>Type</th><th>Asset</th><th>Account</th>
        <th class="right">Shares</th><th class="right">Price</th><th class="right">Net amount</th>
        <th class="right">Fee / tax</th><th>Description</th>
      </tr></thead>
      <tbody>${rows.map((tx) => {
        const type = tx.type || '';
        const feeTax = (tx.fee || 0) + (tx.tax || 0);
        const description = tx.description || '';
        const shortDesc = description.length > 42 ? description.slice(0, 42) + '…' : description;
        const px = isNum(tx.price) && tx.price > 0
          ? `${number(tx.price, 4)}${tx.original_currency ? ' ' + esc(tx.original_currency) : tx.currency && tx.currency !== 'EUR' ? ' ' + esc(tx.currency) : ''}`
          : '—';
        return `<tr>
          <td class="num" title="${esc(tx.datetime || tx.date)}">${esc(dateTime(tx.datetime || tx.date))}</td>
          <td><span class="tx-type ${txTypeClass(type)}">${esc(txTypeLabel(type))}</span></td>
          <td><div class="asset-cell"><div class="asset-avatar">${esc(initials(tx.name || type))}</div><div><strong>${esc(tx.name || '—')}</strong><span class="ticker-tag">${esc(tx.symbol || '')}</span></div></div></td>
          <td><span class="badge ${tx.account_type === 'PEA' ? 'positive' : 'neutral'} sm">${esc(tx.account_type || 'DEFAULT')}</span></td>
          <td class="right num">${isNum(tx.shares) && tx.shares ? formatShares(tx.shares) : '—'}</td>
          <td class="right num">${px}</td>
          <td class="right num ${signClass(tx.cash_flow)}"><strong>${signedMoney(tx.cash_flow)}</strong></td>
          <td class="right num ${signClass(feeTax)}">${Math.abs(feeTax) > 0.0001 ? signedMoney(feeTax) : '—'}</td>
          <td title="${esc(description)}">${esc(shortDesc) || '—'}</td>
        </tr>`;
      }).join('')}</tbody></table>`;
  }
  const total = state.txTotal;
  const start = total === 0 ? 0 : state.tx.offset + 1;
  const end = Math.min(state.tx.offset + state.tx.limit, total);
  $('#txPager').innerHTML = `
    <span>Showing ${start}–${end} of ${total} transaction${total === 1 ? '' : 's'}</span>
    <div class="row-actions">
      <button class="btn ghost small" type="button" data-page="prev" ${state.tx.offset <= 0 ? 'disabled' : ''}>← Previous</button>
      <button class="btn ghost small" type="button" data-page="next" ${end >= total ? 'disabled' : ''}>Next →</button>
    </div>`;
}

// ---------------------------------------------------------------------------
// Import
// ---------------------------------------------------------------------------

function setCsvText(text, filename) {
  const area = $('#csvText');
  if (area) area.value = text;
  state.importFilename = filename || 'upload.csv';
  state.importPreview = null;
  const drop = $('#dropzone');
  if (drop) {
    drop.classList.add('has-file');
    const strong = drop.querySelector('strong');
    const span = drop.querySelector('span');
    if (strong) strong.textContent = state.importFilename;
    if (span) span.textContent = 'File loaded · check the import to preview changes';
  }
  const btn = $('#importBtn');
  if (btn) { btn.disabled = true; btn.textContent = 'Import'; }
}

function renderImportReport(report, actual) {
  const container = $('#importReport');
  const sub = $('#importReportSub');
  if (!container) return;
  const parsed = report.parsed != null ? report.parsed : 0;
  const rows = report.rows_total != null ? report.rows_total : parsed;
  const imported = report.imported != null ? report.imported : 0;
  const duplicates = report.duplicates != null ? report.duplicates : 0;
  const errors = report.error_count != null ? report.error_count : (report.errors || []).length;
  const warnings = report.warnings || [];
  if (sub) {
    sub.textContent = actual
      ? `Imported ${imported} new row${imported === 1 ? '' : 's'} from ${report.filename || state.importFilename}.`
      : `Preview for ${state.importFilename}: ${parsed} valid row${parsed === 1 ? '' : 's'} parsed.`;
  }

  const parts = [];
  if (actual && imported > 0) {
    parts.push(`<div class="report-ok"><span>✓</span><span>Transactions added. Market prices are being fetched in the background.</span><a class="btn primary small" href="#overview">View overview →</a></div>`);
  } else if (actual && imported === 0) {
    parts.push(`<div class="report-ok" style="background:#eff6ff;border-color:#bfdbfe;color:#1e40af"><span>i</span><span>No new rows were added: everything in this file was already imported.</span></div>`);
  }

  parts.push(`<div class="report-grid">
    <div class="report-stat"><span>Parsed rows</span><strong>${parsed}</strong></div>
    <div class="report-stat ${imported > 0 ? 'good' : ''}"><span>${actual ? 'Imported' : 'New rows'}</span><strong>${imported}</strong></div>
    <div class="report-stat ${duplicates > 0 ? 'warn' : ''}"><span>Duplicates skipped</span><strong>${duplicates}</strong></div>
    <div class="report-stat ${errors > 0 ? 'bad' : ''}"><span>Errors</span><strong>${errors}</strong></div>
  </div>`);

  if (report.essentials_only) {
    const filtered = report.filtered_out || 0;
    parts.push(`<div class="muted" style="margin-bottom:8px">Essentials-only import: private metadata removed${filtered ? ` · <strong>${filtered}</strong> non-portfolio row${filtered === 1 ? '' : 's'} skipped` : ''}.</div>`);
  }

  if (report.date_min || report.date_max) {
    parts.push(`<div class="muted" style="margin-bottom:8px">Date range: <strong>${esc(dateLong(report.date_min))}</strong> → <strong>${esc(dateLong(report.date_max))}</strong> · ${(report.instruments || []).length} instrument${(report.instruments || []).length === 1 ? '' : 's'}${report.accounts ? ' · accounts: ' + esc(Object.keys(report.accounts).join(', ')) : ''}</div>`);
  }

  if ((report.duplicate_samples || []).length) {
    parts.push(`<div class="report-section"><h4>Duplicate rows skipped (already imported)</h4><ul class="report-list">${report.duplicate_samples.map((d) =>
      `<li>${esc(dateLong(d.date))} · <strong>${esc(txTypeLabel(d.type))}</strong> · ${esc(d.name || '—')}${d.symbol ? ' <span class="ticker-tag">' + esc(d.symbol) + '</span>' : ''} · ${signedMoney(d.amount)}</li>`
    ).join('')}</ul>${duplicates > report.duplicate_samples.length ? `<div class="muted" style="margin-top:5px">…and ${duplicates - report.duplicate_samples.length} more duplicates.</div>` : ''}</div>`);
  }

  if ((report.errors || []).length) {
    parts.push(`<div class="report-section"><h4>Rows with errors (skipped)</h4><ul class="report-list">${report.errors.map((e) =>
      `<li class="err">Row ${esc(e.row)}: ${esc(e.error)}</li>`
    ).join('')}</ul>${errors > report.errors.length ? `<div class="muted" style="margin-top:5px">…and ${errors - report.errors.length} more errors.</div>` : ''}</div>`);
  }

  if (warnings.length) {
    parts.push(`<div class="report-section"><h4>Warnings</h4><ul class="report-list">${warnings.map((w) =>
      `<li class="warn">${esc(w.row ? w.row + ': ' : '')}${esc(w.message || '')} · ${esc(w.type || '')} ${esc(w.symbol || '')}</li>`
    ).join('')}</ul></div>`);
  }

  if (!(report.duplicate_samples || []).length && !(report.errors || []).length && warnings.length === 0) {
    parts.push(`<div class="muted" style="margin-top:10px">No duplicates or errors found ${actual ? '' : 'in this file that are not already in the database'}.</div>`);
  }
  container.innerHTML = parts.join('');
}

function importEssentialsOnly() {
  return !!($('#essentialsOnlyCheck') && $('#essentialsOnlyCheck').checked);
}

async function previewImport() {
  const text = ($('#csvText') && $('#csvText').value) || '';
  if (!text.trim()) { toast('Drop a CSV file or paste CSV text first', true); return; }
  const replace = !!( $('#replaceCheck') && $('#replaceCheck').checked);
  const essentialsOnly = importEssentialsOnly();
  const previewBtn = $('#previewBtn');
  const importBtn = $('#importBtn');
  if (previewBtn) { previewBtn.disabled = true; previewBtn.textContent = 'Checking…'; }
  try {
    const report = await api('/api/import/preview', {
      method: 'POST', body: { csv: text, replace, essentials_only: essentialsOnly },
    });
    state.importPreview = report;
    renderImportReport(report, false);
    if (importBtn) {
      importBtn.disabled = !(report.parsed > 0);
      importBtn.textContent = report.imported > 0 ? `Import ${report.imported} new row${report.imported === 1 ? '' : 's'}` : 'Import';
    }
  } catch (err) {
    state.importPreview = null;
    if (importBtn) importBtn.disabled = true;
    $('#importReport').innerHTML = `<div class="report-list"><li class="err">${esc(err.message)}</li></div>`;
    toast(err.message, true);
  } finally {
    if (previewBtn) { previewBtn.disabled = false; previewBtn.textContent = 'Check import'; }
  }
}

async function doImport() {
  const text = ($('#csvText') && $('#csvText').value) || '';
  if (!text.trim()) { toast('Nothing to import', true); return; }
  const replace = !!($('#replaceCheck') && $('#replaceCheck').checked);
  const essentialsOnly = importEssentialsOnly();
  const btn = $('#importBtn');
  if (btn) { btn.disabled = true; btn.textContent = 'Importing…'; }
  try {
    const report = await api('/api/import', {
      method: 'POST',
      body: {
        csv: text, filename: state.importFilename || 'upload.csv', replace,
        essentials_only: essentialsOnly,
      },
    });
    state.importPreview = null;
    renderImportReport(report, true);
    if (btn) { btn.disabled = true; btn.textContent = 'Import'; }
    await refreshState();
    await loadImportHistory();
    if (state.refresh && state.refresh.running) startPolling();
    const msg = report.imported > 0
      ? `${report.imported} transaction${report.imported === 1 ? '' : 's'} imported${report.duplicates ? ', ' + report.duplicates + ' duplicates skipped' : ''}`
      : (report.duplicates ? 'All rows were already imported — nothing added' : 'Nothing to import');
    toast(msg, report.imported === 0 && report.duplicates === 0);
  } catch (err) {
    toast(err.message, true);
    if (btn) { btn.disabled = false; btn.textContent = 'Import'; }
  }
}

async function addManualTransaction(event) {
  event.preventDefault();
  const btn = $('#manualAddBtn');
  const payload = {
    date: ($('#manualDate') && $('#manualDate').value) || '',
    type: ($('#manualType') && $('#manualType').value) || '',
    account_type: ($('#manualAccount') && $('#manualAccount').value) || '',
    symbol: (($('#manualTicker') && $('#manualTicker').value) || '').trim(),
    asset_class: ($('#manualAsset') && $('#manualAsset').value) || '',
    shares: ($('#manualShares') && $('#manualShares').value) || '',
    price: ($('#manualPrice') && $('#manualPrice').value) || '',
    amount: ($('#manualAmount') && $('#manualAmount').value) || '',
  };
  if (btn) { btn.disabled = true; btn.textContent = 'Adding…'; }
  try {
    const data = await api('/api/transactions', { method: 'POST', body: payload });
    const tx = data.transaction || {};
    toast(`${txTypeLabel(tx.type)} added${tx.symbol ? ' · ' + tx.symbol : ''}`);
    for (const selector of ['#manualTicker', '#manualShares', '#manualPrice', '#manualAmount']) {
      const input = $(selector);
      if (input) input.value = '';
    }
    state.summary = null;
    await refreshState();
    if (state.route === 'activity') await loadActivity();
    if (state.refresh && state.refresh.running) startPolling();
  } catch (err) {
    toast(err.message, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'Add transaction'; }
  }
}

function readCsvFile(file) {
  if (!file) return;
  if (file.size > 100 * 1024 * 1024) { toast('File is too large (100 MB max)', true); return; }
  const reader = new FileReader();
  reader.onload = () => {
    setCsvText(String(reader.result || ''), file.name);
    previewImport();
  };
  reader.onerror = () => toast('Could not read the file', true);
  reader.readAsText(file);
}

async function doDemo() {
  if (!state.empty) {
    if (!window.confirm('Load the demo portfolio in addition to your current data?')) return;
  }
  try {
    toast('Loading demo portfolio…');
    const report = await api('/api/demo', { method: 'POST', body: {} });
    await refreshState();
    if (state.refresh && state.refresh.running) startPolling();
    if (report.imported > 0) {
      toast(`${report.imported} demo transactions loaded — fetching prices…`);
      if (location.hash !== '#overview' && location.hash !== '') location.hash = '#overview';
      else await loadOverview();
    } else {
      toast('Demo data is already in the portfolio');
      if (location.hash !== '#overview' && location.hash !== '') location.hash = '#overview';
      else await loadOverview();
    }
  } catch (err) {
    toast(err.message, true);
  }
}

async function loadImportHistory() {
  try {
    const data = await api('/api/imports');
    const batches = data.batches || [];
    const container = $('#importHistory');
    if (!container) return;
    if (!batches.length) {
      container.innerHTML = '<div class="placeholder">No imports yet.</div>';
      return;
    }
    container.innerHTML = `<table class="data">
      <thead><tr><th>When</th><th>File</th><th class="right">Rows</th><th class="right">Imported</th><th class="right">Duplicates</th><th class="right">Errors</th></tr></thead>
      <tbody>${batches.map((b) => `<tr>
        <td>${esc(dateTime(b.imported_at))}</td>
        <td><code>${esc(b.filename || 'upload.csv')}</code></td>
        <td class="right num">${b.rows_total || 0}</td>
        <td class="right num">${b.rows_imported || 0}</td>
        <td class="right num">${b.rows_duplicate || 0}</td>
        <td class="right num ${b.rows_error ? 'neg' : ''}">${b.rows_error || 0}</td>
      </tr>`).join('')}</tbody></table>`;
  } catch (err) {
    toast(err.message, true);
  }
}

// ---------------------------------------------------------------------------
// Settings
// ---------------------------------------------------------------------------

async function loadSettings() {
  try {
    const settings = await api('/api/settings');
    state.settings = settings;
    const cash = $('#setIncludeCash');
    const bench = $('#setBenchmark');
    const rf = $('#setRiskFree');
    if (cash) cash.value = ['auto', 'on', 'off'].includes(settings.include_cash) ? settings.include_cash
      : (settings.include_cash === '1' || settings.include_cash === 'true' ? 'on' : settings.include_cash === '0' || settings.include_cash === 'false' ? 'off' : 'auto');
    if (bench) bench.value = settings.default_benchmark || '';
    if (rf) rf.value = isNum(settings.risk_free) ? (settings.risk_free * 100).toFixed(2).replace(/\.?0+$/, '') : '0';
    if (!state.stats) await refreshState();
    renderMarketInfo();
    await loadInstruments();
  } catch (err) {
    toast(err.message, true);
  }
}

function renderMarketInfo() {
  const container = $('#marketDataInfo');
  if (!container) return;
  const s = state.stats || {};
  const resolved = s.resolved_instruments || 0;
  const total = s.instruments || 0;
  container.innerHTML = [
    ['Transactions', number(s.transactions || 0, 0)],
    ['Instruments resolved', `${resolved} / ${total}`],
    ['History range', s.first_date ? `${dateShort(s.first_date)} → ${dateShort(s.last_date)}` : '—'],
    ['Last price refresh', s.last_refresh ? `${timeAgo(s.last_refresh)} (${dateTime(s.last_refresh)})` : 'never'],
    ['Last import', s.last_import ? timeAgo(s.last_import) : 'never'],
    ['Data version / mode', `${s.data_version || 1} · ${state.settings ? state.settings.include_cash : 'auto'}`],
  ].map(([label, value]) => `<div><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('');
}

async function loadInstruments() {
  try {
    const data = await api('/api/instruments');
    state.instruments = data.instruments || [];
    renderInstruments(state.instruments);
  } catch (err) {
    toast(err.message, true);
  }
}

function renderInstruments(rows) {
  const container = $('#instrumentsTable');
  if (!container) return;
  if (!rows.length) {
    container.innerHTML = '<div class="placeholder">No instruments yet. Import transactions first.</div>';
    return;
  }
  const statusLabel = {
    resolved: 'Resolved', manual: 'Manual', low_confidence: 'Low confidence',
    unresolved: 'Unresolved', pending: 'Pending',
  };
  container.innerHTML = `<table class="data">
    <thead><tr>
      <th>CSV symbol</th><th>Instrument</th><th>Yahoo symbol</th><th>Status</th>
      <th>Currency</th>
    </tr></thead>
    <tbody>${rows.map((inst) => {
      const status = inst.status || 'pending';
      const statusClass = status === 'manual' ? 'resolved' : status;
      return `<tr>
        <td><code>${esc(inst.symbol)}</code><div class="muted">${inst.transactions || 0} tx</div></td>
        <td><strong>${esc(inst.resolved_name || inst.name || '—')}</strong><div class="muted">${esc(inst.asset_class || '')}${inst.resolved_name && inst.name && inst.resolved_name !== inst.name ? ' · CSV: ' + esc(inst.name) : ''}</div></td>
        <td>
          <form class="instrument-form" data-symbol="${esc(inst.symbol)}">
            <input type="text" value="${esc(inst.yahoo_symbol || '')}" placeholder="auto" spellcheck="false" aria-label="Yahoo symbol for ${esc(inst.symbol)}" data-symbol-input="${esc(inst.symbol)}">
            <button class="btn ghost small" type="submit">Save</button>
          </form>
        </td>
        <td><span class="status-dot ${esc(statusClass)}"></span>${esc(statusLabel[status] || status)}${inst.error ? `<div class="muted neg">${esc(inst.error)}</div>` : ''}</td>
        <td>${esc(inst.currency || '—')}</td>
      </tr>`;
    }).join('')}</tbody></table>`;
}

async function saveInstrument(symbol, yahooSymbol, button) {
  if (button) { button.disabled = true; button.textContent = 'Saving…'; }
  try {
    const data = await api('/api/instruments/' + encodeURIComponent(symbol), {
      method: 'POST', body: { yahoo_symbol: yahooSymbol },
    });
    const resolvedName = data.instrument && (data.instrument.resolved_name || data.instrument.yahoo_symbol);
    toast(yahooSymbol ? `Mapping saved: ${symbol} → ${resolvedName || yahooSymbol}` : `Mapping reset to automatic for ${symbol}`);
    startPolling();
    setTimeout(() => { loadInstruments().catch(() => {}); }, 1200);
  } catch (err) {
    toast(err.message, true);
    if (button) { button.disabled = false; button.textContent = 'Save'; }
  }
}

async function saveSettings(event) {
  event.preventDefault();
  const includeCash = $('#setIncludeCash').value;
  const benchmark = $('#setBenchmark').value.trim();
  const rfPercent = parseFloat($('#setRiskFree').value || '0');
  if (!Number.isFinite(rfPercent)) { toast('Risk-free rate must be a number', true); return; }
  try {
    const data = await api('/api/settings', {
      method: 'POST',
      body: { include_cash: includeCash, default_benchmark: benchmark, risk_free: rfPercent / 100 },
    });
    state.settings = data;
    state.summary = null;
    await refreshState();
    toast('Settings saved');
  } catch (err) {
    toast(err.message, true);
  }
}

async function deleteAllData() {
  if (!window.confirm('Delete all transactions, prices, mappings and import history? This cannot be undone.')) return;
  try {
    await api('/api/data/delete', { method: 'POST', body: { confirm: 'DELETE' } });
    state.summary = null;
    state.compare = null;
    state.compareTicker = '';
    state.compareScopes = ['cto', 'pea', 'btc'];
    syncCompareScopeChecks();
    state.holdings = [];
    toast('All data deleted');
    await refreshState();
    if (location.hash !== '#overview' && location.hash !== '') location.hash = '#overview';
    else await route();
  } catch (err) {
    toast(err.message, true);
  }
}

// ---------------------------------------------------------------------------
// Events / init
// ---------------------------------------------------------------------------

function debounce(fn, wait = 280) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), wait);
  };
}

function bindEvents() {
  window.addEventListener('hashchange', () => { route().catch((err) => toast(err.message, true)); });

  $('#globalBanner').addEventListener('click', (event) => {
    if (event.target.closest('[data-action="refresh"]')) triggerRefresh(true);
  });
  $('#refreshBtn').addEventListener('click', () => triggerRefresh(true));
  $('#settingsRefreshBtn').addEventListener('click', () => triggerRefresh(true));
  $('#emptyDemoBtn').addEventListener('click', doDemo);
  $('#demoBtn').addEventListener('click', doDemo);

  // Import
  const dropzone = $('#dropzone');
  const fileInput = $('#fileInput');
  dropzone.addEventListener('click', () => fileInput.click());
  dropzone.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); fileInput.click(); }
  });
  ['dragenter', 'dragover'].forEach((name) => dropzone.addEventListener(name, (event) => {
    event.preventDefault(); dropzone.classList.add('drag');
  }));
  ['dragleave', 'dragend'].forEach((name) => dropzone.addEventListener(name, () => dropzone.classList.remove('drag')));
  dropzone.addEventListener('drop', (event) => {
    event.preventDefault(); dropzone.classList.remove('drag');
    const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
    if (file) readCsvFile(file);
  });
  fileInput.addEventListener('change', () => {
    const file = fileInput.files && fileInput.files[0];
    if (file) readCsvFile(file);
    fileInput.value = '';
  });
  $('#csvText').addEventListener('input', () => {
    state.importPreview = null;
    const btn = $('#importBtn');
    if (btn) { btn.disabled = true; btn.textContent = 'Import'; }
  });
  $('#replaceCheck').addEventListener('change', () => {
    if (($('#csvText').value || '').trim()) previewImport();
  });
  $('#essentialsOnlyCheck').addEventListener('change', () => {
    if (($('#csvText').value || '').trim()) previewImport();
  });
  $('#previewBtn').addEventListener('click', previewImport);
  $('#importBtn').addEventListener('click', doImport);

  // Manual transaction
  $('#manualTxForm').addEventListener('submit', addManualTransaction);

  // Compare
  $('#compareForm').addEventListener('submit', (event) => {
    event.preventDefault();
    const ticker = $('#tickerInput').value.trim();
    if (!ticker) { toast('Enter a ticker, ISIN or name', true); return; }
    state.compareTicker = ticker;
    loadCompare(ticker, state.comparePeriod);
  });
  $('#presetChips').addEventListener('click', (event) => {
    const chip = event.target.closest('.chip');
    if (!chip) return;
    const ticker = chip.dataset.ticker;
    $('#tickerInput').value = ticker;
    state.compareTicker = ticker;
    loadCompare(ticker, state.comparePeriod);
  });
  $('#comparePeriods').addEventListener('click', (event) => {
    const btn = event.target.closest('button[data-period]');
    if (!btn) return;
    state.comparePeriod = btn.dataset.period;
    $$('#comparePeriods button').forEach((b) => b.classList.toggle('active', b === btn));
    if (state.compareTicker) loadCompare(state.compareTicker, state.comparePeriod, state.compareScopes);
  });
  $('#compareScopes').addEventListener('change', (event) => {
    const input = event.target.closest('input[type="checkbox"]');
    if (!input) return;
    const selected = $$('#compareScopes input[type="checkbox"]:checked').map((box) => box.value);
    if (!selected.length) {
      input.checked = true;
      toast('Select at least one portfolio scope', true);
      return;
    }
    state.compareScopes = normalizeCompareScopes(selected);
    if (state.compareTicker) loadCompare(state.compareTicker, state.comparePeriod, state.compareScopes);
  });

  // Friends
  $('#friendsRefreshBtn').addEventListener('click', () => {
    loadFriends().catch((err) => toast(err.message, true));
  });
  $('#friendsSearch').addEventListener('input', (event) => {
    state.friendsSearch = event.target.value;
    renderFriendsDirectory();
  });
  $('#view-friends').addEventListener('click', (event) => {
    const compareBtn = event.target.closest('[data-compare-action]');
    if (compareBtn) {
      compareAction(compareBtn.dataset.compareAction, compareBtn.dataset.userId);
      return;
    }
    const btn = event.target.closest('[data-friend-action]');
    if (!btn) return;
    const action = btn.dataset.friendAction;
    if (action === 'compare') {
      openFriendCompare(btn.dataset.userId, btn.dataset.userName);
      return;
    }
    friendAction(action, btn.dataset.userId);
  });
  $('#friendComparePeriods').addEventListener('click', (event) => {
    const btn = event.target.closest('button[data-period]');
    if (!btn) return;
    state.friendComparePeriod = btn.dataset.period;
    $$('#friendComparePeriods button').forEach((b) => b.classList.toggle('active', b === btn));
    if (state.friendCompareId) loadFriendCompare();
  });
  ['friendOwnScopes', 'friendScopes'].forEach((id) => {
    const node = document.getElementById(id);
    if (!node) return;
    node.addEventListener('change', (event) => {
      const input = event.target.closest('input[type="checkbox"]');
      if (!input) return;
      const checked = $$(`#${id} input[type="checkbox"]:checked`).map((box) => box.value);
      if (!checked.length) {
        input.checked = true;
        toast('Select at least one portfolio scope', true);
        return;
      }
      const normalized = normalizeCompareScopes(checked);
      if (id === 'friendOwnScopes') state.friendCompareOwnScopes = normalized;
      else state.friendCompareFriendScopes = normalized;
      if (state.friendCompareId) loadFriendCompare();
    });
  });

  // Overview
  $('#perfTabs').addEventListener('click', (event) => {
    const btn = event.target.closest('button[data-period]');
    if (!btn) return;
    loadPerformance(btn.dataset.period);
  });

  // Holdings
  $('#holdingsFilter').addEventListener('click', (event) => {
    const btn = event.target.closest('button[data-bucket]');
    if (!btn) return;
    state.holdingsBucket = btn.dataset.bucket;
    $$('#holdingsFilter button').forEach((b) => b.classList.toggle('active', b === btn));
    renderHoldingsTable();
  });
  $('#holdingsSearch').addEventListener('input', (event) => {
    state.holdingsSearch = event.target.value;
    renderHoldingsTable();
  });

  // Activity
  $('#txAccount').addEventListener('change', (event) => {
    state.tx.account = event.target.value; state.tx.offset = 0; loadTransactions().catch((err) => toast(err.message, true));
  });
  $('#txType').addEventListener('change', (event) => {
    state.tx.type = event.target.value; state.tx.offset = 0; loadTransactions().catch((err) => toast(err.message, true));
  });
  $('#txSearch').addEventListener('input', debounce((event) => {
    state.tx.q = event.target.value.trim(); state.tx.offset = 0; loadTransactions().catch((err) => toast(err.message, true));
  }, 280));
  $('#txReset').addEventListener('click', () => {
    state.tx.account = ''; state.tx.type = ''; state.tx.q = ''; state.tx.offset = 0;
    $('#txSearch').value = '';
    loadActivity().catch((err) => toast(err.message, true));
  });
  $('#txPager').addEventListener('click', (event) => {
    const btn = event.target.closest('button[data-page]');
    if (!btn || btn.disabled) return;
    if (btn.dataset.page === 'prev') state.tx.offset = Math.max(0, state.tx.offset - state.tx.limit);
    else state.tx.offset += state.tx.limit;
    loadTransactions().catch((err) => toast(err.message, true));
  });

  // Settings
  $('#settingsForm').addEventListener('submit', saveSettings);
  $('#deleteDataBtn').addEventListener('click', deleteAllData);
  const instrumentsTable = $('#instrumentsTable');
  instrumentsTable.addEventListener('submit', (event) => {
    const form = event.target.closest('.instrument-form');
    if (!form) return;
    event.preventDefault();
    const symbol = form.dataset.symbol;
    const input = form.querySelector('input');
    const button = form.querySelector('button');
    saveInstrument(symbol, input ? input.value.trim() : '', button);
  });
}

async function init() {
  setupCharts();
  bindEvents();
  const manualDate = $('#manualDate');
  if (manualDate && !manualDate.value) {
    const now = new Date();
    manualDate.value = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  }
  try {
    await refreshState();
  } catch (err) {
    toast('Cannot reach the server: ' + err.message, true);
  }
  fillPresets();
  await route();
  if (state.refresh && state.refresh.running) startPolling();
}

document.addEventListener('DOMContentLoaded', init);


