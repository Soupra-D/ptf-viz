# Folio — local portfolio dashboard

Folio is a local web app that turns a Trade Republic–style transactions CSV
into a performance dashboard. It values your portfolio in EUR, splits
performance across **CTO**, **PEA** and **BTC**, and compares your returns with
any index or ETF ticker you would look up on Google Finance.

Everything runs locally with the Python standard library, SQLite and a vendored
copy of Chart.js. There are no external Python dependencies to install.

## Features

- **CSV import with duplicate detection** — upload or paste an export matching
  [`schema.txt`](schema.txt). Rows are deduplicated by `transaction_id` (or by
  an economic-content hash when there is no id), both against existing data
  and within the same file. You can preview a file before importing, see row
  errors and duplicate warnings, append to existing data, or replace it.
  Enable **Import essentials only** (`essentials_only: true`) to keep only
  portfolio-relevant rows and fields, dropping card/bank activity and private
  counterparty, IBAN, payment-reference and MCC metadata.
- **Manual transaction entry** — add one transaction at a time from the
  **Import** view using a dense inline row that wraps responsively, with
  option lists for type, account and asset class. Enter a ticker and
  shares/price (or amount), and choose labels such as **Buy**/**Sell**; the
  backend stores the existing technical values (`BUY`, `SELL`, `DEFAULT`,
  `PEA`, `STOCK`, `FUND`, `CRYPTO`).
- **Live market valuation** — prices come from Yahoo Finance, converted to EUR
  using ECB reference rates (via Frankfurter, with a Yahoo FX fallback). ISINs
  are resolved to Yahoo symbols automatically and flagged when confidence is
  low; any mapping can be overridden in Settings.
- **Performance summary** — total value, cash, holdings value, invested
  capital, P&L and money-weighted details, with returns over 1D, 1W, 1M, 3M,
  6M, YTD, 1Y, 5Y and all-time, plus annualised all-time return (CAGR), annual
  calendar returns, volatility, Sharpe ratio and maximum drawdown.
- **Sub-portfolio breakdown** — separate performance, value and allocation for
  CTO (`DEFAULT` account excluding crypto), PEA (`PEA` account) and BTC
  (crypto holdings).
- **Benchmark comparison** — enter a Google Finance ticker such as `CW8:EPA`,
  `AAPL:NASDAQ`, `.INX:INDEXSP`, a Yahoo symbol such as `^GSPC` / `SPY`, or an
  ETF name. Tick any combination of CTO, PEA and BTC checkboxes to compare
  that composition. Multi-bucket selections show each component line plus the
  combined SUM line against the benchmark. Series are rebased to 100 in EUR
  over the selected window (or from the portfolio's first data point when the
  requested period is longer), with relative return, correlation, beta,
  tracking error, information ratio and annual returns side by side.
- **Friends & friend comparison** — open **Friends** to see other users,
  send or accept friend requests, and remove friends. Accepted friends can
  compare their portfolios side by side, choosing CTO, PEA, BTC or any
  combination independently for each person, over 1M, 6M, YTD, 1Y, 5Y or
  all-time windows. The comparison shows indexed growth, returns by period,
  risk and relative metrics, and annual returns.
- **Quality screen & DCF** — enter a ticker on the **Quality & DCF** page to
  pull annual fundamentals from a selectable free data source and score six
  Graham-style quality indicators: revenue CAGR, FCF CAGR, average ROIC,
  net debt / FCF, share count change and FCF margin. Each indicator has a
  pass/fail tile and a history chart (revenue, FCF & SBC, FCF per share, ROIC,
  net debt / FCF, share count change, FCF margin and gross margin), plus a
  five-year DCF projection and historical P/E chart.
- **Holdings and activity views** — current positions by bucket with cost
  basis and P&L, searchable/filterable transaction history, and CSV export.
  Each holding has a quick snapshot edit and an **Advanced edit** panel for
  dated (`YYYY-MM-DD`) buy/sell rows: add, update or delete trades so cost
  basis, performance history and benchmark comparison are recalculated from
  the full dated ledger.
- **Accounts, sessions and user management** — first-run administrator setup,
  password login/logout, HttpOnly server-side sessions, three-attempt account
  lockout, per-user portfolio databases, and an account page for changing
  passwords and administering users (create, unlock, disable/enable, reset
  password, delete).

## Quick start

Requires Python 3.10+ (no `pip install` needed).

```bash
./run.sh                 # http://127.0.0.1:8000
# or
python3 app.py --port 8123
```

Open the address shown in the terminal. On first run, create the first
administrator account on the sign-in page; it keeps the existing
`data/portfolio.db` so an earlier local install keeps its data. Then either:

1. go to **Import** and drop your Trade Republic CSV, or
2. click **Load demo portfolio** to import the bundled
   [`demo/sample_transactions.csv`](demo/sample_transactions.csv).

Demo data is generated for 2022–2025-style trades and deposits and can be
re-imported safely; duplicate rows are skipped. The first user's database lives
in `data/portfolio.db`; every later user gets `data/users/user-<id>.db`. Delete
a user's data (or use **Delete all data** in Settings) to start over.

## Accounts, sessions and multi-user isolation

- **First-run setup.** `data/accounts.sqlite3` stores accounts and sessions.
  When it has no users, the sign-in page asks for a username and a password of
  at least 12 characters and creates the first administrator. For Docker and
  automated deployments, set `FOLIO_ADMIN_PASSWORD` (and optionally
  `FOLIO_ADMIN_USERNAME`, default `admin`) before first start to bootstrap the
  first administrator. Passwords must be at least 12 characters, and known
  placeholder values are rejected. Existing accounts are never modified by
  these variables. The bootstrap account must choose a new password on first
  sign-in before any other page or API is available. User 1 is bound to
  `data/portfolio.db` for backwards compatibility with existing installs;
  additional users get isolated `data/users/user-<id>.db` databases.
- **Sessions.** Login issues a random token in an `HttpOnly`, `SameSite=Lax`
  cookie. Only its SHA-256 digest is stored in SQLite. The default lifetime is
  7 days; set `FOLIO_SESSION_TTL` (300–7776000 seconds) to change it. Every
  API route except `/api/health`, `/api/auth/status`, `/api/auth/login`,
  `/api/auth/setup` and `/api/auth/logout` requires a valid session, and
  unauthenticated page requests redirect to `/login.html`.
- **Passwords and lockout.** Passwords are hashed with `scrypt` and a random
  per-user salt. Three failed logins lock the account and revoke its sessions
  until an administrator clicks **Unlock**. Changing or resetting a password
  revokes sessions for that account. The new password must differ from the
  current one when changing it yourself.
- **User administration.** Open **Account** from the top bar. Administrators
  can create users (optionally administrators), unlock locked accounts,
  disable/enable accounts, reset passwords and delete non-primary users and
  their portfolio databases. Administrators cannot disable or delete their own
  account or remove the last active administrator.
- **Production/SaaS checklist.** Serve over HTTPS through a TLS-terminating
  reverse proxy, set `FOLIO_COOKIE_SECURE=1` if the proxy does not send
  `X-Forwarded-Proto: https`, bind Folio behind the proxy, and persist the
  whole `data/` directory (accounts plus every user's portfolio database).
  Back up `data/accounts.sqlite3` together with `data/portfolio.db` and
  `data/users/`. `FOLIO_ADMIN_PASSWORD` is a one-time bootstrap secret: after
  the forced password change it is ignored on later restarts. For Docker
  Compose, copy `.env.example` to `.env` and replace the placeholder before
  deploying. To reset all accounts on an install, stop Folio and remove
  `data/accounts.sqlite3`; the next startup or setup page creates a fresh
  administrator attached to `data/portfolio.db`.

## How the numbers work

- **Returns are time-weighted (TWR).** Daily portfolio value is tracked from
  reconstructed positions and cash; deposits and withdrawals are removed from
  the daily return so performance is comparable across periods and with an
  index.
- **Valuation mode.** `include_cash=auto` values the full portfolio (securities
  plus cash) when deposits are present, and falls back to holdings-only mode
  otherwise. `on` and `off` force the choice in Settings.
- **Buckets.** `CTO` is the `DEFAULT` account excluding crypto, `PEA` is the
  `PEA` account, and `BTC` is crypto holdings. Cash stays in the account that
  holds it.
- **CSV signs.** `amount` is treated as the signed gross trade value; `fee` and
  `tax` are negative costs. Cash movement per row is
  `cash_flow = amount + fee + tax`. Deposits/withdrawals are external flows.
- **Splits.** Yahoo split events scale positions. If a CSV `SPLIT` row matches
  a Yahoo split within 10 days it is not applied twice; otherwise the CSV
  description ratio / share count is used.
- **Cost basis.** Average-cost method in EUR, including fees and taxes from
  each transaction. Income (dividends, interest), fees, taxes and realised P&L
  are reported separately.
- **Benchmarks** use Yahoo adjusted closes (dividends reinvested) converted to
  EUR with the same ECB rates. Comparison periods are anchored on the last
  date where both portfolio and benchmark data exist.
- **CAGR** is the constant yearly rate that compounds the all-time TWR over
  the same number of calendar days.
- **Quality indicators** use annual statements normalised across providers:
  revenue growth and FCF growth are 5-year CAGRs; ROIC is
  `EBIT × (1 − tax / pretax) / average invested capital` averaged over five
  years; net debt / FCF uses the latest fiscal year; share count change is the
  total change over five years; FCF margin is the five-year average. When a
  provider returns fewer fiscal years, the summary uses the available window
  and the page displays a warning.

## CSV format

The importer accepts a header row anywhere in the file (a short preamble and
UTF-8 BOM are fine), with `,` or `;` delimiters, and common header aliases such
as `ISIN` → `symbol`, `Transaction Type` → `type`, `Fees` → `fee`. Numbers may
use `1,234.56` or `1.234,56` formatting. Missing optional columns are allowed;
a missing `date` or `type` produces a row error.

The authoritative column definitions are in [`schema.txt`](schema.txt). The
full export header is:

```
datetime,date,account_type,category,type,asset_class,name,symbol,shares,
price,amount,fee,tax,currency,original_amount,original_currency,fx_rate,
description,transaction_id,counterparty_name,counterparty_iban,
payment_reference,mcc_code
```

Key fields:

| Column | Notes |
| --- | --- |
| `date` / `datetime` | `YYYY-MM-DD` or ISO timestamp; `DD.MM.YYYY` / `DD/MM/YYYY` also accepted |
| `account_type` | `DEFAULT` or `PEA` |
| `category` | `CASH`, `TRADING`, `CORPORATE_ACTION`, `DELIVERY` |
| `type` | e.g. `CUSTOMER_INPAYMENT`, `BUY`, `SELL`, `DIVIDEND`, `INTEREST_PAYMENT`, `SPLIT`, `MERGER`, `TRANSFER_OUT`, … |
| `asset_class` | `STOCK`, `FUND`, `CRYPTO` |
| `symbol` | ISIN (e.g. `US0378331005`) or `BTC` |
| `shares`, `price` | Quantity and native trade price |
| `amount`, `fee`, `tax` | Signed EUR amounts |
| `currency` | Portfolio currency, `EUR` |
| `original_amount`, `original_currency`, `fx_rate` | Original trade currency details |
| `transaction_id` | Preferred deduplication key |

Unknown extra columns are ignored. Rows that fail validation are skipped and
reported with their CSV line number; valid rows in the same file are still
imported. Both `/api/import/preview` and `/api/import` accept boolean
`essentials_only` (default `false`): when `true`, only portfolio-relevant types
are imported (card transactions, card fees and direct-debit banking rows are
skipped and reported as `filtered_out`), and non-essential fields
(`category`, `original_amount`, `counterparty_name`, `counterparty_iban`,
`payment_reference`, `mcc_code`) are cleared before deduplication/storage.

## Market data and offline behaviour

- Charts: `https://query2.finance.yahoo.com/v8/finance/chart/...` (fallback
  `query1.finance.yahoo.com`).
- Symbol search: Yahoo Finance search API.
- FX: `https://api.frankfurter.dev/v1/...` (ECB rates), with Yahoo
  `EUR<CCY>=X` as fallback.
- Prices and FX are cached in SQLite and refreshed in the background when
  stale. If Yahoo is unreachable for a symbol, the last cached price is used
  and marked stale; if there are no prices at all, trade prices from the CSV
  are used and a warning is shown.
- Auto-resolution is persisted per ISIN. In **Settings → Instrument mapping**
  you can set a manual Yahoo symbol (or reset to auto); the new symbol is
  validated by fetching its chart before saving.

### Fundamental data sources

The **Quality & DCF** page lets you choose the data source per lookup:

| Source | API | Key | Notes |
| --- | --- | --- | --- |
| SEC EDGAR | `data.sec.gov/api/xbrl/companyfacts` | none | Official US-listed 10-K XBRL data, full history. Set `SEC_USER_AGENT` to your app/contact string for SEC fair-access etiquette (a local fallback is used). |
| EODHD | `eodhd.com/api/fundamentals` | `EODHD_API_KEY` | Global stocks, one request returns all statements; free key has a daily cap. |
| Alpha Vantage | `alphavantage.co/query` | `ALPHAVANTAGE_API_KEY` | Global stocks, 4 requests per lookup (3 statements + overview); free tier is limited to 25 requests/day. |
| Financial Modeling Prep | `financialmodelingprep.com/stable` | `FMP_API_KEY` | Global stocks, 4 requests per lookup; free tier has a daily request cap. |
| Yahoo Finance | `query1.finance.yahoo.com/ws/fundamentals-timeseries` | none | Unofficial endpoint, global, but free annual data only covers 4 fiscal years, so 5-year indicators use the available 3-year window and show a warning. |

Set keyed providers' keys in the environment before starting Folio, for
example `ALPHAVANTAGE_API_KEY=... FMP_API_KEY=... EODHD_API_KEY=... python3 app.py`.
Unconfigured keyed sources are disabled in the source selector with a hint.

Each analysed ticker is stored in the local SQLite `fundamental_cache` table
with its last update time. The next lookup for the same ticker and source shows
the last update and asks whether to **Use cached data** or **Update data**
(`refresh=1` bypasses the cache and calls the provider). This keeps the daily
Alpha Vantage/FMP/EODHD request limits under control. Provider responses are
also cached in memory per process/day.

See [Accounts, sessions and multi-user isolation](#accounts-sessions-and-multi-user-isolation)
for authentication, per-user databases and production deployment notes.

## Project layout

```
app.py                    stdlib HTTP server, auth middleware, JSON API, static/CSV serving
portfolio/
  auth.py                 scrypt accounts, hashed sessions, user admin, DB isolation
  db.py                   SQLite schema, data access, per-context database path
  importer.py             CSV parsing, normalisation, dedup, preview/import
  market.py               Yahoo charts/search, FX, ticker resolution, per-user refresh
  analytics.py            positions, cash, TWR, buckets, risk, compare
  fundamentals.py         free fundamentals providers, 6 quality indicators, P/E
static/
  index.html, styles.css, app.js
  login.html, account.html, account.js  sign-in, password and user management
  stock.html, stock.js    Quality screen, indicator charts, DCF projection
  vendor/chart.umd.min.js vendored Chart.js
demo/sample_transactions.csv
tools/make_demo.py        regenerate the demo CSV from live market data
tests/                    offline unit and HTTP API tests
schema.txt                authoritative CSV schema
run.sh                    convenience launcher
```

### HTTP API

The frontend uses a small JSON API: `GET /api/health`,
`GET /api/auth/status`, `GET /api/account`, `GET /api/users` (admin),
`GET /api/state`, `GET /api/summary`, `GET /api/performance?period=`,
`GET /api/holdings`, `GET /api/transactions`, `GET /api/instruments`,
`GET /api/imports`, `GET /api/settings`, `GET /api/compare?ticker=&period=&scope=`,
where `scope` is `all` or a comma-separated subset of `cto`, `pea`, `btc`:
`GET /api/benchmark/resolve?q=`, `GET /api/refresh/status`,
`GET /api/stock/providers`, `GET /api/stock-analysis?ticker=&provider=`,
`GET /api/stock-pe?ticker=&provider=`, `GET /api/export.csv`,
`GET /api/holdings/transactions?bucket=&symbol=`. Authentication
`POST` routes are `/api/auth/setup`, `/api/auth/login` and `/api/auth/logout`;
account routes are `/api/account/password` and `/api/users/{create,unlock,disable,enable,reset-password,delete}` (admin only). Existing `POST` routes cover
import/preview (with optional `essentials_only` boolean), manual transactions
(`POST /api/transactions` or `/api/transactions/manual`), holding snapshot
edits (`POST /api/holdings/edit`), advanced dated trades
(`POST /api/holdings/transactions` and `/api/holdings/transactions/delete`,
aliases under `/api/holdings/advanced`), settings, instrument overrides,
refresh, benchmark testing and data deletion.

## Tests

The test suite is offline: market calls are stubbed and each test uses a
temporary SQLite database.

```bash
python3 -m unittest discover -s tests -v
```

Coverage includes CSV parsing and deduplication, TWR and external-flow
handling, valuation modes, FX conversion, split handling, bucket values, risk
metrics, annual returns, benchmark alignment and currency conversion, ticker
resolution, chart parsing, FX fallback, authentication/session flows, lockout
and unlock, administrator user management, per-user database isolation, and an
in-process HTTP API smoke test.

## Regenerating the demo

`tools/make_demo.py` downloads historical prices and FX to rebuild
`demo/sample_transactions.csv`. It only needs to be run when refreshing the
demo; the committed file works offline.

```bash
python3 tools/make_demo.py
```

## Limitations

- Designed for Trade Republic–style exports and EUR portfolios; other brokers
  may need schema adjustments.
- Corporate actions other than splits and simple mergers are not modelled.
- ISIN auto-resolution relies on Yahoo search and name similarity; always
  check the mapping in Settings, especially for less common ETFs.
- Benchmark history is limited to what Yahoo provides (and the benchmark's
  inception date), so long windows may be partial.
- The tool is for personal analysis only and is not investment advice.
