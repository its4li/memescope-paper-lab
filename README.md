# MemeScope Paper Lab

Local-first, **paper-trading-only** lab for scanning Solana memecoin pairs through a read-only provider and
evaluating a deterministic, rule-based strategy. It never places, signs, or broadcasts a real trade or blockchain
transaction, and it does not connect to a wallet, exchange account, swap router, custody provider, or
private key.

> **Discovery scope.** The optional live adapter performs query-based pair search over the results the
> provider returns; it is not a global feed of every newly created Solana pair.

> **SYNTHETIC DEMO DATA.** The default mode uses deterministic fixtures, not live market data. No result
> from this tool is a forecast, a safety guarantee, or evidence that a strategy is profitable.

## What it does

1. **Scanner** — loads pairs from the configured read-only provider (default: deterministic synthetic demo
   fixtures), stores every field with its source, observation time, and verification status, and visibly
   reports provider errors and data freshness.
2. **Explainable risk assessment** — deterministic, configurable rules produce a 0–100 score with per-factor
   points, observed facts, heuristic suspicions, reason codes, and timestamps. Missing, stale, or
   unverified critical fields fail closed to `HOLD_INSUFFICIENT_DATA` or `REJECT`.
3. **Paper trading** — a single simulated account (default $30) with at most one open position, explicit
   fees, slippage, latency, partial fills, blocked sells, a stop-loss that exists only in the simulator, and
   a fully reconciling ledger.
4. **Historical backtest (synthetic only)** — strictly timestamp-ordered simulation on clearly labelled
   synthetic bars. No future candles or future metadata can decide an earlier trade.
5. **Dashboard, journal, exports** — Persian RTL UI, auditable rejected/held tokens, trade journal, ledger
   view, JSON/CSV export. All timestamps are stored in UTC and rendered in local time.

## Explicit non-goals

- No real trading, no wallet connection, no private keys, seed phrases, passwords, or exchange credentials.
- No "live trading" switch, hidden or disabled.
- No Telegram commands or trading actions.
- No claim that any token is safe or that simulated profits predict real returns.
- No LLM trade decisions: the bundled `llm` config section is explicitly disabled and cannot place orders or
  change risk limits. An LLM subscription is not API access; this project works with no LLM at all.

## Requirements

- Python 3.12+
- No network access is needed for tests or for the default demo mode.
- No credentials are needed.

## Setup

```bash
cd MemeScope\ Paper\ Lab
python3.12 -m venv .venv
source .venv/bin/activate           # Windows: .venv\Scripts\activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env                # optional
```

## Run

```bash
python -m memescope
```

This binds to `127.0.0.1:8000` by default, starts the background scanner after a one-second delay, and
opens `http://127.0.0.1:8000/` in your browser. Useful variants:

```bash
python -m memescope --no-browser --port 8010
python -m memescope --host 127.0.0.1
```

Remote binding is **refused**, not merely discouraged: any non-loopback `bind_host`, or `allow_remote_bind: true`,
fails configuration validation and startup with a clear error, because this MVP has no authentication layer.
There is no "allow it anyway" switch.

If port 8000 is busy, pass `--port 8010` (or set `MEMESCOPE_PORT`).

## Test

```bash
python -m pytest -q
```

The suite runs fully offline and without credentials. It covers scoring, missing/unknown data, thresholds,
fees, slippage, partial fills, stop-loss behavior, blocked sells, risk limits, duplicate scanners, lease
recovery, provider outage handling, backtest timestamp ordering, ledger reconciliation, API exports, and
static proof that no transaction-submitting code path exists.

## Architecture

| Module | Responsibility |
| --- | --- |
| `memescope/config.py` | Validated Pydantic configuration, safe-mode enforcement, `.env` overrides |
| `memescope/models.py` | Provenance-preserving snapshot model, risk decision model, historical bars |
| `memescope/db.py` | SQLite schema/migrations, transactions, JSON helpers |
| `memescope/providers/` | Provider protocols: deterministic demo, optional read-only DexScreener, synthetic history |
| `memescope/risk.py` | Deterministic explainable risk engine (no network, no LLM, no database access) |
| `memescope/paper.py` | The only execution code: paper orders, fees, slippage, partial fills, ledger, reconciliation |
| `memescope/backtest.py` | Isolated in-memory historical simulator with strict timestamp ordering |
| `memescope/scanner.py` | Rate-limited scan coordinator with database lease against duplicate scanners |
| `memescope/services.py` | Application wiring, views, backtest persistence, exports |
| `memescope/app.py` | FastAPI routes, security headers, local static UI serving |
| `memescope/templates/`, `memescope/static/` | Persian RTL dashboard |

### Data flow

```
provider (read-only) ─▶ TokenSnapshot (per-field provenance)
        │
        ▼
Scanner: lease + rate limit ─▶ snapshots + assessments in SQLite
        │
        ▼
RiskEngine (deterministic, fail-closed) ─▶ score + breakdown + reason codes
        │
        ▼
PaperEngine: BUY / SELL / BLOCKED paper orders ─▶ positions + trades + ledger
        │
        ▼
Dashboard · Journal · Reconciliation · JSON/CSV export · Synthetic backtest
```

## Configuration

All thresholds and weights live in [`config/demo.yaml`](config/demo.yaml) and are validated at startup:

- Weight keys must match the risk factors exactly and sum to 100.
- Critical field names are validated against a known allow-list.
- Threshold ranges are range-checked; contradictory thresholds fail startup.
- Unknown keys fail validation (for example, a stray `live_trading` key).
- `llm.enabled` is a literal `false`; `paper_trading_only` is a literal `true`.
- Demo defaults include a 65-point minimum score, one open position, and a 14% stop-loss. These are
  **unvalidated demo values, not recommendations**.

## Schema and migrations

SQLite is initialized automatically with versioned migrations in `memescope/db.py` (`schema_migrations`).
Tables: `scans`, `snapshots`, `assessments`, `portfolios`, `positions`, `trades`, `orders`, `ledger`,
`scan_leases`, `provider_requests`, and `backtest_runs`. `positions` has a partial unique index enforcing one
`OPEN` position. Foreign keys are enabled, WAL mode is used for file databases, and `busy_timeout` is set.
The database path defaults to `data/memescope.db` (git-ignored); delete that file to reset local paper state.

## Data sources and provider limitations

### Default: deterministic synthetic demo (`data_mode: demo`)

- No network, no credentials.
- Every row, field, ledger entry, export, and UI badge is marked `SYNTHETIC`.
- Nine deterministic scenarios exercise pass, hold, and reject paths.
- Synthetic history (three tokens, 120 one-minute bars each) exercises stop-loss, risk-deterioration, and
  end-of-data exits, plus cooldown and one-position limits.

### Optional: read-only DexScreener snapshots (`data_mode: dexscreener`)

Verified against the public DexScreener API reference at `https://docs.dexscreener.com/api/reference`
(documented rate limits include 300 requests/minute for pair search endpoints). The adapter:

- Calls only `GET /latest/dex/search?q=...` over HTTPS, with timeouts, no redirects, and a
  configurable request cap that also reserves a margin below the documented limit.
- **Discovery scope is query-based pair search, not global discovery.** It scans only the pairs returned
  for the configured `search_queries`; it does **not** enumerate every newly created Solana pair, and no
  claim of complete or real-time new-pair coverage is made. A dedicated new-pairs feed would have to be
  verified against the provider's documentation and implemented separately.
- Maps only fields present in the documented response: price, liquidity, 24h volume, 24h buy/sell
  transaction counts, and pair creation time.
- **Does not** receive mint/freeze authority, LP lock/burn verification, holder concentration, unique-wallet
  counts, wash-trade heuristics, or developer-wallet evidence. Those fields stay absent and the risk engine
  therefore returns `HOLD_INSUFFICIENT_DATA`. This is deliberate fail-closed behavior, not a bug.
- DEX Screener's own documentation states its data comes from its indexer and is processed automatically
  without human moderation; treat every field as unverified for our purposes beyond what the API returns.
- Terms of use were not retrievable programmatically (HTTP 403), so this adapter stays disabled by default
  and must be enabled explicitly after you review the provider's terms yourself. Never scrape private
  endpoints or bypass access controls.

Enable explicitly:

```yaml
data_mode: "dexscreener"
dexscreener:
  enabled: true
```

or via environment: `MEMESCOPE_DATA_MODE=dexscreener MEMESCOPE_DEXSCREENER_ENABLED=true`.

No other chain is wired in for this MVP; chain-specific code is isolated behind provider interfaces.

## Risk engine details

Nine weighted factors (demo weights sum to 100):

| Factor | Weight | Fails closed when |
| --- | --- | --- |
| `authorities` (mint/freeze) | 20 | Field missing/unverified/stale, or active authority |
| `liquidity_lock` (verifiable LP lock/burn) | 15 | Lock status unverifiable or secured ratio too low |
| `holder_concentration` (top-10 / top-1) | 15 | Missing/invalid or above configured limits |
| `pool_depth_impact` (liquidity + estimated impact) | 15 | Missing, below minimum liquidity, or above max impact |
| `pair_age` | 10 | Missing/invalid creation time or pair too new |
| `buy_sell_balance` | 8 | Missing or imbalanced |
| `unique_wallets` | 7 | Missing, too few, or low wallet/transaction ratio |
| `wash_volume` (heuristics) | 6 | Missing, or repeat/volume-to-liquidity heuristics high |
| `developer_history` | 4 | Unverified linkage is reported as UNKNOWN, never as proof |

Labels: `PAPER_BUY_CANDIDATE`, `HOLD_INSUFFICIENT_DATA`, `REJECT`. A `FAIL` factor forces `REJECT`; any
missing/stale/unverified critical field forces at least `HOLD_INSUFFICIENT_DATA` or `UNKNOWN` for any
blocking factor. The score is sum-based (0–100) and is never presented as a probability or safety guarantee.
`developer_history` is deliberately the one non-blocking factor: unverified creator linkage earns zero
points, stays `UNKNOWN`, and never forces `HOLD` because the tool must not treat absence of evidence as an
accusation. Its reason code is visible in every breakdown.

## Paper trading assumptions

- Starting simulated balance: **$30** (configurable), no deposits or withdrawals.
- At most **one** open paper position (enforced by a partial unique index and engine checks).
- Position size: 20% of available paper cash by default; orders above cash, above the configured
  position limit, or above 0.5% of observed liquidity are rejected.
- Costs: 100 bps taker fee, 75 bps base slippage plus latency (5 bps/second of configured latency) plus a
  liquidity penalty, capped by `max_slippage_pct`. If a number cannot be estimated, the order is blocked and
  the reason is journaled.
- Partial fills: when an order exceeds half the liquidity cap, a deterministic partial fill ratio applies
  and only the filled notional is debited.
- Failed/blocked sells: a deterministic hash-based failure model (0% in demo defaults, 100% in tests)
  and liquidity/quote checks can block a sell. Blocked sells create a `BLOCKED` order row with no ledger
  change; the position stays open.
- Stop-loss: exists only in the simulator. Fast price gaps, thin liquidity, or unavailable quotes can make
  simulated exits differ from real execution.
- Ledger: every balance change is an explicit row; reconciliation verifies ledger sum, cash balance,
  per-trade PnL identity and cash identity, cost components, open-position cost basis, and the
  one-position limit. Cash must equal opening balance + realized PnL − open cost basis.
- Open-position PnL is reported three ways: gross unrealized PnL, estimated exit costs (fee + slippage
  from the same model the simulator uses), and net liquidation PnL. If a fresh quote or liquidity is
  missing, the value is `UNKNOWN`/`None` rather than zero.
- Order validation order is deterministic: invalid notional → open-position limit → quote
  identity/freshness → cooldown → paper cash → configured position cap → observed liquidity cap →
  simulated failure. A rejected order writes only a `REJECTED` order row and never changes cash,
  positions, trades, or the ledger.
- Rounding: notional and cash to 1e-8, prices to 1e-10, quantities to 1e-12, all `ROUND_HALF_UP`;
  tests assert these exponents and that quantity × effective price reconciles to filled notional.

### Backtest assumptions

- Only clearly labelled synthetic history is accepted in this MVP; unlabelled "real" history is rejected.
- Duplicate timestamps per pair are rejected; bars are sorted strictly by timestamp.
- Each bar's snapshot must match the bar's chain, pair, and token address, and no field may be observed
  after the bar's timestamp — otherwise the backtest refuses the input with a validation error.
- Every critical observation is re-checked at decision time; future-dated, stale, missing, or mismatched
  data fails closed to `HOLD_INSUFFICIENT_DATA`/`REJECT` instead of scoring.
- Observation timestamps are preserved: execution overlays only a synthetic execution price for the bar
  being executed, it never rewrites the original observation time of other fields.
- Decisions use that bar's close only; entries/exits happen at the next bar's open or a later intrabar
  stop/take-profit level, so future candles, future holder counts, or later metadata cannot affect an
  earlier trade (tested).
- Drawdown comes from a portfolio-equity series (cash + net liquidation value of the open position,
  net of estimated exit fee and slippage), not only from closed trades, so an intratrade decline is
  counted. The closed-trades-only figure is reported separately as `closed_trades_only_max_drawdown_*`.
- Survivorship/coverage limits: only the three fixture tokens exist; no inference about omitted tokens.

## Metrics

Shown with sample size and assumptions: closed trade count, win rate, net PnL after assumed costs,
average win/loss, expectancy, profit factor, and maximum drawdown. No-trade and no-loss cases return
`UNKNOWN`/undefined rather than fabricated ratios. Metrics are descriptive statistics of a small simulated
sample and are not ranked by win rate alone. Maximum drawdown is computed from the portfolio-equity series
(cash plus marked open positions net of estimated exit costs) and labelled with its source; a
closed-trades-only drawdown is kept alongside it under `closed_trades_only_max_drawdown_*`.

## Security and reliability

- Parameterized SQL everywhere; Pydantic validation on all external and provider inputs.
- Missing/malformed/out-of-range provider values are omitted, not coerced.
- Provider timeouts, outages, rate limits, and malformed responses fail the scan without fabricating data.
- Database lease prevents duplicate background scanners; interrupted scans are marked orphaned on restart.
- Loopback binding by default; CSP `default-src 'self'`, `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY`, no CORS wildcard.
- Only `GET` and narrow `POST` routes exist; `PUT`/`PATCH`/`DELETE` return 405; no docs/openapi routes.
- No secrets in logs or UI. `.env.example` holds placeholders only; `.env`, database files, and generated
  state are git-ignored.
- Demo fixtures are labelled `SYNTHETIC` in storage, UI, logs/journal, and exports.

## REST endpoints (read-mostly, local)

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/` | Persian RTL dashboard |
| GET | `/api/config` | Safe configuration summary |
| GET | `/api/dashboard` | Balances, PnL, open position, freshness, errors |
| GET | `/api/tokens` | Assessed tokens including HOLD/REJECT |
| GET | `/api/tokens/{pair}/assessments` | History for one pair |
| POST | `/api/scans` | Run one scan now |
| GET | `/api/journal` | Orders, trades, ledger, reconciliation |
| POST | `/api/paper/close` | Close the open paper position (requires confirmation phrase) |
| GET/POST | `/api/backtest` | Read latest / run synthetic backtest |
| GET | `/api/reconciliation` | Ledger reconciliation report |
| GET | `/api/export.json`, `/api/export.csv`, `/api/tokens.csv`, `/api/ledger.csv` | JSON report and CSV exports |

## Known limitations

- Synthetic fixtures are not market data; no performance claim can be derived from them.
- The optional live read-only adapter intentionally cannot satisfy most critical security fields and will
  usually produce `HOLD_INSUFFICIENT_DATA`.
- No real historical archive provider is implemented, so "backtest" means synthetic-history simulation.
- Provider discovery is query-based pair search over returned results; it does not enumerate all new pairs.
- No notifications/Telegram integration (kept out of scope; the scanner boundary is ready for
  notification-only adapters later).
