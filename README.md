# MemeScope Paper Lab

Local-first, **paper-trading-only** lab for scanning Solana memecoin pairs through read-only providers
(including a keyless GeckoTerminal adapter) and evaluating a deterministic, rule-based strategy. It never
places, signs, or broadcasts a real trade or blockchain transaction, and it does not connect to a wallet,
exchange account, swap router, custody provider, or private key.

> **Discovery scope.** GeckoTerminal `new_pools` is a limited discovery feed: first page only, up to 20
> pools per page, pools created in the provider's recent 48-hour window. It is not complete Solana coverage.
> The optional DexScreener adapter is query-based pair search over returned results, not a global feed.

> **Discovery vs OHLCV.** A historical OHLCV candle does **not** prove the app discovered a pool at that
> past time. `first_seen_at` is recorded only from local discovery observations. OHLCV closes are market
> marks, never guaranteed executable prices.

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
6. **Evidence evaluation** — forward-paper report with sample count, exposure time, net PnL after modeled
   costs, average win/loss, expectancy, profit factor, marked-to-market max drawdown, chronological
   train/validation/test segments (no tuning on test), all discovered/rejected candidates, a close-mark
   buy-and-hold baseline, and a cautious viability status (`not_enough_evidence_to_assess_profitability`
   unless sample thresholds are met).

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
- No credentials or API keys are needed. The GeckoTerminal adapter is keyless and sends no auth headers.

## Setup

```bash
cd MemeScope\ Paper\ Lab
python3.12 -m venv .venv
source .venv/bin/activate           # Windows: .venv\Scripts\activate
python -m pip install --upgrade pip
python -m pip install -e '.[dev]'   # editable install + test tools
cp .env.example .env                # optional
```

The equivalent runtime-only install is `python -m pip install -r requirements.txt`.

## Run

```bash
python -m memescope
```

This binds to `127.0.0.1:8000` by default and opens `http://127.0.0.1:8000/` in your browser.
The web app does **not** start an always-running background collector on launch; run a scan from the
dashboard/API or use the manually started, bounded collection command below. Useful variants:

```bash
python -m memescope --no-browser --port 8010
python -m memescope --host 127.0.0.1
```

### One-shot live smoke test (keyless, read-only, one request)

```bash
python -m memescope.smoke
```

This performs exactly **one** public GET to
`https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page=1&include=base_token,quote_token`
with no API key and no auth headers, no pagination loop, no retry loop, no OHLCV call and no pending-pool
refresh in smoke mode — including when an injected GeckoTerminal provider has retries or OHLCV enabled in
its normal configuration. It validates the persisted observation through the existing scanner path and
enforces the 12-pool evaluation cap before any optional mint-authority RPC lookup, so at most 12
`getAccountInfo` lookups occur when that RPC is explicitly enabled with a URL, and zero when it is not
(deferred/overflow pools never trigger RPC). It prints a compact JSON summary using the real database
schema: provider/chain/timestamps, reported/returned counts, per-pool status (evaluated, queued/deferred,
or excluded), score and threshold, risk label/reason codes, missing critical fields, queue/defer or
exclusion reason, associated provider errors, raw-response status/hash summary, evaluation/queued/excluded
counts, separate `market_page_requests` and `authority_lookup_requests` counts, paper order and paper
position counts, reconciliation state, request budget, and the coverage limitation (`latest pools returned
by provider`, first page only, up to 20 pools, recent 48h window; not complete Solana coverage).

- Default audit DB: `data/memescope-smoke.db` (separate from forward paper data; pass `--db PATH` to use
  another database, including `data/memescope.db` to feed the dashboard/paper workflow).
- `--fixture` uses the deterministic demo provider and labels the output `SYNTHETIC_FIXTURE` (never live).
- The optional `live-smoke` GitHub Actions workflow (`workflow_dispatch` only) runs this same bounded
  command without credentials; the regular test workflow remains fully offline.
- Live output is labelled `LIVE_PROVIDER_DATA`; missing fields, malformed JSON, timeouts, HTTP errors and
  429s are reported concisely with redacted errors and a non-zero exit code where appropriate.
- Provider attribution: GeckoTerminal / CoinGecko keyless API (`Powered by CoinGecko`). Review the
  CoinGecko API Terms before extended use; keyless endpoints share an IP-based pool of about 5 calls/minute
  and are not intended for production or scheduled high-frequency polling.

### Live-data paper mode (explicit start, read-only data, simulated trading)

```bash
python -m memescope.live --live-data --paper --scans 1
python -m memescope.live --live-data --paper --quote --scans 1
# equivalent: python -m memescope.collect --live-data --paper [--quote] [--scans N]
```

`--live-data` and `--paper` must be given together; without them the application, default config, and
test suite stay offline/synthetic. Starting live-paper mode sets `data_mode=geckoterminal`,
`geckoterminal.enabled=true`, and `live_paper.enabled=true`, prints
`LIVE READ-ONLY MARKET DATA - PAPER TRADING SIMULATED ONLY`, then runs the same bounded foreground
collection and paper simulator. Every order row carries `execution_label=SIMULATED_PAPER`,
`fill_result`, `quote_source`, `quote_status`, and a deterministic unique `signal_key`; trades, positions,
ledger rows, equity marks, journal views, dashboard/API summaries, and execution results are labelled
simulated, with PnL labelled `SIMULATED_PAPER_PNL`. Replaying the same signal (same side, identity,
snapshot/assessment, reason/exit reason, requested size or quantity) returns the existing order instead of
creating a duplicate, including after a restart (enforced by a unique index and a race-safe insert).

`live_paper.require_order_quotes=true` (literal) means a live-paper fill is never fabricated from a
snapshot mid-price: the engine requires a trustworthy size quote for the intended order (USDC input for
buys, the stored position raw amount for sells) plus verified `base_token_decimals`. If the quote is
disabled, rate-limited, times out, malformed, mismatched, or decimals are unknown, the order is stored as
`BLOCKED` / unfilled (`fill_result=UNFILLED`, `quote_status=UNKNOWN`) and no cash,
position, trade, or ledger change occurs. Existing exit rules only are used (`STOP_LOSS`,
`RISK_DETERIORATION`, `TAKE_PROFIT`, `QUOTE_UNAVAILABLE`); an unavailable exit quote produces a blocked
UNFILLED sell row with the position left open. The configured fee/slippage/partial-fill model is applied
on top of the quote, and the quote is never mapped into the risk engine's
`estimated_price_impact_pct` (that critical field stays absent/UNKNOWN under live provider data).

**Optional keyless quote source (`quote`, disabled by default).** Documented contract checked before
implementation: `https://developers.jup.ag/docs/swap` and
`https://developers.jup.ag/docs/api-reference/swap/order` — Jupiter Swap API V2 base
`https://api.jup.ag/swap/v2`; `GET /swap/v2/order?inputMint=...&outputMint=...&amount=...` without a
`taker` returns a quote with `transaction: null`; no API key or auth header; keyless limit is about 0.5
requests/second. The adapter sends one sequential GET per quote with no retries, no auth/API-key header,
a local 30/minute and 2-second minimum interval limiter, validated HTTPS base URL (no userinfo/query/
fragment), and suppresses HTTP client URL logging. Only the fixed provider label `readonly_quote_v2` and
normalized quote fields (`inAmount`, `outAmount`, `feeBps`, `priceImpact` as percentage points, `router`,
`requestId`, raw response SHA-256) are persisted; the configured base URL, hostname, path, and any URL
secrets never enter logs, errors, snapshots, order details, or SQLite. A quote is a read-only sizing aid,
never an executed trade, a transaction broadcast, or a guaranteed fill; the response's `transaction` is
ignored. The paper balance model treats 1 USDC ≈ 1 USD for sizing, which is a documented simulation
assumption, not a guarantee.

### Bounded forward paper-data collection (manual start, clean stop)

```bash
MEMESCOPE_DATA_MODE=geckoterminal MEMESCOPE_GECKOTERMINAL_ENABLED=true \
  python -m memescope.collect --scans 3
```

This is a manually started, **bounded** foreground command (default 3 scans, maximum 100). It uses the
existing scanner with the conservative configured cadence (`effective_scan_interval_seconds`, default
120 seconds) and the 5 requests/minute keyless budget; `--interval SECONDS` can only lengthen the cadence,
never shorten it. `--db PATH` overrides the configured forward database. Press `Ctrl+C` or send `SIGTERM`
to request a clean stop: the in-flight scan completes, the scan lease is released, no new scan starts,
and a final JSON summary reports how many scans completed. No daemon, scheduler, or automatic collector is
installed or started on app launch. Each scan records raw responses (with SHA-256), per-field provenance,
canonical `(chain, pool_address)` discovery with immutable local `first_seen_at`, optional provider
`pair_created_at`, assessments (including HOLD/REJECT candidates and reasons), and links to the existing
paper-only simulator. All timestamps are stored in UTC and rendered locally in the UI.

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
static proof that no transaction-submitting code path exists. It also covers the GeckoTerminal adapter with
mocked HTTP transports (rate budget, 429/Retry-After, bounded 5xx retries, 4xx, malformed JSON, incomplete
pools, duplicate pools, page/limit caps, malformed/future OHLCV candles), raw-response provenance and
`first_seen_at` immutability, migrations 1→5, point-in-time provider replay, baseline/cost math, chronological segments, marked-to-market drawdown, exposure, and evidence-viability thresholds. New
offline tests cover the one-shot smoke summary, live-vs-synthetic labeling, missing/invalid fields,
malformed JSON, timeouts, 429 without retry, duplicate pools, UTC timestamps, clean bounded-collection stop,
provider request-limit enforcement, provider status fields, default 12-pool cap queueing, configured-cap
queue rotation, oversized-page overflow queueing, bounded queue-limit exclusions, pending-pool refresh via
the documented pool-by-address endpoint, failed/stale refresh fail-closed paper rules, snapshot-version
history and replay isolation, single-GET smoke behavior with pre-populated deferred queues, per-pool smoke
reports, LP amount fail-closed rules, SPL mint account parsing and read-only RPC authority evidence,
smoke and normal-scanner RPC lookup capping (at most 12 selected evaluations, zero when disabled, none for
deferred/overflow pools), fixed-label RPC credential redaction across snapshots/rows/logs/exceptions,
JSON-RPC envelope/account validation, and global request-budget coverage across new_pools + pending
refreshes + multiple OHLCV endpoints and retries without making network calls. Additional live-paper
tests use MockTransport fixtures only (no live provider or RPC calls) and cover the 12-pool cap before
enrichment with zero deferred lookups, GeckoTerminal rate limiting, null `reserve_in_usd` and null
`market_cap_usd`, `unique_traders_h24` validation/provenance (including missing/invalid staying unknown),
quote-derived simulated buy/sell sizing with fee and slippage accounting and ledger reconciliation,
partial fills quoting only the filled size, quote-unavailable/disabled/unknown-decimals orders recorded
unfilled/unknown without mid-price fabrication, existing stop-loss/risk-deterioration/take-profit exits
driven only by live quotes, blocked exit quotes leaving positions open, idempotent order replay across a
file-database restart, zero-trade/no-signal outcomes with explicit rejection reasons (for example 12 pools
rejected `PAIR_TOO_NEW` under the 5-minute age rule), quote base-URL secrets never appearing in logs,
errors, order details, or SQLite, and static security tests proving the buy/sell path cannot sign or
broadcast and that the RPC guard remains active.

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
| `memescope/scanner.py` | Rate-limited scan coordinator with lease, bounded coverage/queue rotation, and DB audit |
| `memescope/smoke.py` | One-shot keyless GeckoTerminal read-only smoke command and compact audit summary |
| `memescope/collect.py` | Manually started bounded forward paper-data collection command with clean stop and `--live-data --paper [--quote]` |
| `memescope/live.py` | Explicit `--live-data --paper` CLI alias that delegates to `memescope.collect` |
| `memescope/services.py` | Application wiring, provider status, views, backtest persistence, exports |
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
`scan_leases`, `provider_requests`, `backtest_runs`, `equity_marks` (migration 2),
`provider_raw_responses`, `pool_discovery`, `ohlcv_candles`, `evaluation_runs` (migration 3), and
`pool_evaluation_queue` (migration 4).
`positions` has a partial unique index enforcing one `OPEN` position. Foreign keys are enabled, WAL mode
is used for file databases, and `busy_timeout` is set.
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

### Primary keyless provider: GeckoTerminal public API (`data_mode: geckoterminal`)

Official documentation was checked before implementation:

- Keyless Public API: `https://docs.coingecko.com/docs/keyless-public-api` — base URL
  `https://api.geckoterminal.com/api/v2`, no key or auth header, attribution required, shared IP-based
  rate pool of **about 5 calls/minute** (dynamic, varies by server load), exponential backoff on HTTP 429.
- New Pools by Network: `https://docs.coingecko.com/demo/reference/latest-pools-network` — `GET
  /networks/solana/new_pools`, returns pools created in the past 48 hours, **up to 20 pools per page**.
  Pagination beyond 10 pages requires a paid plan; this MVP requests **page 1 only**.
- Pool OHLCV: `https://docs.coingecko.com/demo/reference/pool-ohlcv-contract-address` — `GET
  /networks/solana/pools/{pool_address}/ohlcv/{timeframe}`. Documented params used: `aggregate=5`,
  `limit` (max 1000), `currency=usd`, `token=base`, optional `include_empty_intervals`. Candles are
  `[timestamp, open, high, low, close, volume]`; timestamps are bucket starts in Unix seconds; empty
  intervals are skipped unless requested; each call covers at most a 6-month range; a `before_timestamp`
  candle may include trades after that timestamp.
- API Terms: `https://www.coingecko.com/en/api_terms` (version 5 Sept 2025). Keyless guidelines require
  attribution; the UI footer shows `Powered by CoinGecko` and links to the terms. The terms discourage
  caching/storing data and require refreshing caches at least daily; this local MVP stores raw responses
  and normalized observations for audit/replay and keeps storage local. Review the terms before extended use.

Implemented adapter behavior (no API key, no sign-up, read-only GET only):

- **Conservative global request budget:** default `max_requests_per_minute: 5`, `max_retries: 1`,
  `ohlcv_pools_per_scan: 1`. One budget covers all endpoints used by a scan (`new_pools`, every OHLCV
  call, pending-pool refreshes, and bounded retries): base planned requests `(1 + ohlcv_pools_per_scan) ×
  (1 + max_retries)` (default 4) are reserved in SQLite before fetching, and pending-refresh requests are
  reserved from the remaining per-minute capacity. The adapter also refuses to exceed its per-fetch request
  budget at runtime, including refresh calls. Config validation rejects a base plan above the cap. `base_url`
  is structurally validated as an HTTPS URL with a valid hostname and
  optional base path; userinfo (`user:password@`), query strings and fragments are rejected so credentials
  cannot leak into requests or stored provenance, and validation errors do not echo the rejected URL.
- **Refresh/pacing and queue rotation:** `refresh_seconds: 120` is the minimum background scan interval in
  GeckoTerminal mode (`effective_scan_interval_seconds = max(app.scan_interval_seconds, refresh_seconds)`).
  Manual scans are still subject to the persistent per-minute request budget.
  `max_tokens_per_scan` defaults to 12. Pools beyond the evaluation cap are not discarded: every returned
  pool is evaluated, durably queued/deferred, or explicitly excluded with a stable pool ID and reason, and
  oversized provider responses are mapped defensively rather than silently dropped. The queue is bounded by
  `app.max_queue_size` (default 200); if capacity is full, excess candidates are reported as excluded with
  `QUEUE_LIMIT_EXCEEDED` instead of growing the queue without bound or dropping them silently. Deferred pools
  rotate FIFO across later scans without extra discovery calls or duplicate queue rows. When a pending pool
  is selected and is not present in the current `new_pools` response, the adapter refreshes it through the
  documented keyless pool-by-address endpoint
  (`GET /networks/{network}/pools/{address}?include=base_token,quote_token`) within the same global
  request/minute budget; the shared ceiling remains 5 requests/minute across discovery, pending refresh,
  OHLCV and retries. If the budget cannot refresh every selected pending pool, the remainder stays queued
  with `REFRESH_RATE_BUDGET_DEFERRED`; failed refreshes fail closed to HOLD/REJECT with an explicit reason
  and cannot open a paper position from stale evidence. Every new observation is appended as a new snapshot
  version (old rows are never overwritten), while `first_seen_at` stays immutable and replay only uses
  snapshots available at or before each decision time. Scan results include `coverage` counts and IDs for
  `returned`, `evaluated`, `queued`/`deferred`, and `excluded`, plus refresh/decision snapshot-version
  records; a scan with deferred, refresh-failed, queue-limited, or overflow candidates is `COMPLETED_PARTIAL`
  (or `COMPLETED_PARTIAL_WITH_ERRORS`) rather than `COMPLETED`.
- **Retries:** timeouts/network errors, HTTP 429 and 5xx are retried at most `max_retries` times with
  exponential backoff (`retry_backoff_seconds × 2^attempt`). A numeric `Retry-After` on 429 raises the
  delay, capped at 10 seconds. 4xx (other than 429) and malformed JSON are not retried. Failures are
  recorded in the batch errors and raw-response audit table; missing values are never filled in.
- **Discovery fields mapped:** `price_usd` (base_token_price_usd), `liquidity_usd` (reserve_in_usd),
  `volume_24h_usd`, `buys_24h`, `sells_24h`, `pair_created_at` (pool_created_at),
  `unique_traders_h24` (optional `transactions.h24.unique_traders`, documented as an integer or null),
  and `base_token_decimals` (optional documented token metadata `decimals`, used only for quote sizing,
  not a risk metric). `unique_traders_h24` is its own validated non-negative integer field with field
  provenance; when missing/null/invalid it stays absent (`UNKNOWN`, never coerced to zero) and is never
  substituted for `unique_wallets`. It is a single-pool 24h trader count, **not** a cross-pool unique-wallet
  total and **not** proof of wash trading. `reserve_in_usd: null` remains missing critical liquidity
  (`INVALID_OR_MISSING_LIQUIDITY`); liquidity is never inferred from price, volume, or market cap, and
  `market_cap_usd` is not claimed or mapped when null. Base/quote token identities come from the documented
  `include=base_token,quote_token` data. Everything else is missing.
- **Fail-closed consequence:** GeckoTerminal `new_pools` does not provide verifiable LP lock/burn,
  top-10 holder concentration, unique-wallet counts, wash-trade repeat ratios, or estimated $1k price
  impact. Those critical fields stay absent, so the deterministic risk engine marks real GeckoTerminal
  pools `HOLD_INSUFFICIENT_DATA` and opens no forward paper trade unless additional verified evidence is
  wired. Unavailable holder concentration, LP lock/burn, wash ratio, mint/freeze authority, and price-impact
  evidence stay UNKNOWN/HOLD; market aggregates (including `unique_traders_h24`, volume, or price) are
  never substituted for them. That is intentional: no critical value is guessed.
- **Optional SPL mint/freeze authority evidence:** `memescope/solana_mint.py` contains a pure-Python SPL
  mint account parser and a replaceable read-only `getAccountInfo` source. The guarded config namespace is
  `mint_authority_rpc` (environment overrides `MEMESCOPE_MINT_AUTHORITY_RPC_ENABLED`,
  `MEMESCOPE_MINT_AUTHORITY_RPC_URL`, `MEMESCOPE_MINT_AUTHORITY_RPC_TIMEOUT_SECONDS`); RPC is disabled by
  default with no default endpoint, and enabling requires an explicit HTTPS `url`. Userinfo, query strings
  and fragments are rejected. The raw URL stays in memory only for the outgoing request: snapshots, evidence,
  database rows, error messages and logs store only the fixed safe provider label `configured_rpc`—never
  hostname, subdomain, path, query, userinfo or raw URL (HTTP client request-URL logging is suppressed for
  the call). Requests use one POST with no API key/auth header and no retries. Before authority data is
  trusted, the response must have JSON-RPC `2.0`, the matching request id, a valid non-negative context
  slot, the expected account shape, valid base64 data, a supported SPL/Token-2022 owner program,
  `executable == false`, and `space` equal to the decoded data length; every mismatch or RPC error becomes
  UNKNOWN/HOLD. The parser validates owner program, 82-byte SPL layout, option tags/pubkey consistency and
  initialization; Token-2022 accounts with any unreviewed TLV extension remain UNKNOWN/HOLD with explicit
  evidence instead of claiming extension safety. Only the selected at-most-12 evaluations (normal scanner
  and smoke) may trigger authority lookups; deferred/overflow pools trigger none, and disabled RPC makes zero
  authority calls. Fresh snapshots, pending-pool refreshes and stale fallback snapshots receive authority
  fields with source/hash/slot provenance; RPC errors, malformed accounts or unverified data leave
  authorities UNVERIFIED/MISSING and fail closed.
- **Attribution:** optional live mode displays `Powered by CoinGecko` in the UI footer; README and raw
  provenance link `https://docs.coingecko.com/docs/keyless-public-api`.

Enable explicitly (no key):

```yaml
data_mode: "geckoterminal"
geckoterminal:
  enabled: true
```

or via environment: `MEMESCOPE_DATA_MODE=geckoterminal MEMESCOPE_GECKOTERMINAL_ENABLED=true`.
All limits and env names are in `config/demo.yaml` and `.env.example`.

## Provenance, storage, and point-in-time rules

- **Per-field provenance:** every mapped field stores provider, chain, base token address, pool address,
  local `observed_at` (UTC), `verified`, `synthetic`, endpoint, query string, raw-response SHA-256, and
  `source_timestamp` where the provider supplies one (only `pair_created_at` from `new_pools`). No field
  timestamp is rewritten by fetching or later decisions.
- **Raw responses:** `provider_raw_responses` stores every HTTP response body used (and error/retry
  responses) with scan id, endpoint, query, `fetched_at`, status, SHA-256, content type, and synthetic flag.
- **Discovery record:** `pool_discovery` is keyed by canonical `(chain, pool_address)`. `first_seen_at` is
  the first **local scan time** and is never overwritten; later scans update only `last_seen_at`,
  `last_provider`, `last_scan_id`, and provenance. The first-seen identity fields stay immutable.
- **OHLCV:** `ohlcv_candles` stores normalized candles keyed to their raw response, with bucket-start
  `candle_at`, interval, OHLCV, local `observed_at` (fetch time), provider, pool/token, and synthetic flag.
  OHLCV never inserts a `pool_discovery` row and never sets `first_seen_at`.
- **Migrations:** migration 3 (`provider_raw_responses`, `pool_discovery`, `ohlcv_candles`,
  `evaluation_runs`), migration 4 (`pool_evaluation_queue`), and migration 5 (`orders.signal_key` +
  unique partial index, `fill_result`, `quote_source`, `quote_status`, and `execution_label` simulation
  labels on orders/trades/positions/ledger/equity_marks) are additive only; prior rows are preserved and
  backfilled with `SIMULATED_PAPER` labels, and existing order `fill_result` is derived from its status.
  Rollback = restore the pre-migration database backup, or drop/reverse the added schema and remove the
  corresponding migration marker (tested for migrations 3 and 4); migrations run automatically and
  idempotently on startup.
- **Point-in-time replay:** `build_provider_replay_bars` requires a locally stored discovery snapshot with
  `observed_at <= decision time` (same chain, pool, token, provider and synthetic label); discovery field
  timestamps are preserved. A bar is admitted only when its OHLCV bucket is complete at the decision time
  (`candle_at + interval`) **and** the candle's original local `observed_at` is at or before that decision
  time; `replay_as_of` is only the replay execution cutoff, not the availability time. The close mark keeps
  its original receipt timestamp (the bucket-close time is recorded separately); candles with candle times
  but no local `observed_at` are retrospective-only and are skipped rather than inferred. OHLCV alone
  produces no bars and no discovery. Provider replay fills at next-bar opens or intrabar stop/take-profit
  levels as modeled assumptions; it does not claim executable prices. Mixed synthetic and provider bars are
  rejected unless from one declared source label.

### Backtest, replay, and evaluation limits

- Forward paper data in `evaluation_runs` is the primary evidence report. No threshold tuning is performed;
  scoring/paper config is frozen and hashed (`rules.hash`), and chronological segments (60% train, 20%
  validation, 20% test by time) are reported without refitting on the test segment.
- Viability thresholds: at least 30 closed paper trades and at least 10 closed trades with positive net PnL
  in the final test segment, plus a comparable close-mark baseline when available. Otherwise status is
  `not_enough_evidence_to_assess_profitability`, `positive_paper_evidence_but_baseline_not_comparable`, or a
  cautious "encouraging sample … not proof". Even a positive status is explicitly
  `is_proof_of_profitability: false`.
- The strategy/baseline comparison uses the **same eligible pool cohort** and each pool's exact eligible
  window `[max(evaluation_start, first_seen_at), evaluation_end]` with equal-weight aggregation. No candle
  or strategy trade before a pool's eligible start is used on either side; missing/invalid `first_seen_at`
  excludes that pool visibly and prevents a comparable/excess classification. Baseline marks are
  close-to-close returns between complete eligible candles inside that window with a simplified round-trip
  reduction of `2 × taker_fee_bps + 2 × slippage_bps`; strategy per-pool returns use net realized paper PnL
  over entry notional for closed trades inside the same window (untraded pools count as 0%). The baseline
  is retrospective, not point-in-time evidence, ignores pool depth/path and is not executable. Outputs
  report eligible/included/excluded pool IDs, reasons, per-pool start/end, trade exclusions and cost
  assumptions; if period, cohort or windows are not aligned the result is `NOT_COMPARABLE`/`INSUFFICIENT_DATA`
  and no excess-return classification is made.
- **Stop-loss check interval:** forward stop-loss is evaluated only when scans/decisions run (effective
  interval shown in UI/API). Price gaps, thin liquidity, blocked sells, or missed scans can breach the
  threshold before the next check. The 14% stop-loss is an unvalidated demo value, not a guarantee.
- `SYNTHETIC` labels are preserved in storage, exports, and reports; synthetic and provider sources are
  listed separately and mixing is flagged.

No other chain is wired in for this MVP; chain-specific code is isolated behind provider interfaces.

## Risk engine details

Nine weighted factors (demo weights sum to 100):

| Factor | Weight | Fails closed when |
| --- | --- | --- |
| `authorities` (mint/freeze) | 20 | Field missing/unverified/stale, or active authority |
| `liquidity_lock` (verifiable LP lock/burn) | 15 | Lock status unverifiable, either `lp_locked_usd` or `lp_burned_usd` missing/invalid, or secured ratio too low |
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
accusation. Its reason code is visible in every breakdown. When `lp_lock_verifiable=true`, both
`lp_locked_usd` and `lp_burned_usd` must be present and valid before the LP ratio is computed; a missing or
invalid amount stays UNKNOWN/HOLD, is named with its status in the factor evidence, and is never replaced
with zero.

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
| GET | `/api/evaluations/latest` | Latest persisted forward-paper evaluation report |
| POST | `/api/evaluations/run` | Build and persist a cautious forward-paper evaluation report |
| POST | `/api/replay/run` | Point-in-time paper replay over stored non-synthetic provider snapshots + OHLCV |
| GET | `/api/reconciliation` | Ledger reconciliation report |
| GET | `/api/export.json`, `/api/export.csv`, `/api/tokens.csv`, `/api/ledger.csv` | JSON report and CSV exports |

## Known limitations

- Synthetic fixtures are not market data; no performance claim can be derived from them.
- GeckoTerminal keyless endpoints share a dynamic IP-based pool of about 5 calls/minute, are not
  recommended for production/scheduled polling by the provider, and return only the first page of latest
  Solana pools (max 20, recent 48-hour window). This is limited discovery, not complete coverage.
- GeckoTerminal `new_pools` lacks most critical security fields, so real GeckoTerminal pools normally
  resolve to `HOLD_INSUFFICIENT_DATA`; forward paper trades may be zero. This is fail-closed behavior, not
  an invented pass.
- OHLCV candles are market marks with bucket-start timestamps; empty intervals may be skipped and fills
  from them are modeled assumptions, not guaranteed executable prices. Basic historical access is up to
  six months per the provider docs; pagination beyond 10 pages needs a paid plan.
- Provider-data replay can only use pools with locally stored discovery snapshots; it does not reconstruct
  discovery from OHLCV. Replay fill assumptions (next bar open / stop levels) can differ from real fills.
- Forward equity marks are recorded only when scans/dashboard requests have fresh quotes; stale/absent
  marks leave equity unavailable instead of guessing. Drawdown uses recorded marks.
- No notifications/Telegram integration (kept out of scope; the scanner boundary is ready for
  notification-only adapters later).
- The one-shot smoke command defaults to a separate `data/memescope-smoke.db` audit trail; pass `--db` to
  merge its observations into the forward paper database. It is a bounded verification, not continuous
  collection, and live provider responses depend on network availability and keyless rate limits.
- Bounded collection is manually started and finite (no daemon/service auto-start on app launch); live
  GeckoTerminal pools usually still fail closed to `HOLD_INSUFFICIENT_DATA` because `new_pools` lacks most
  critical security fields. That is intentional and is not evidence of profitability.
- Coverage is explicit but still limited to the first page returned by the provider (max 20 pools, recent
  48h window). Pools beyond the evaluation cap or an oversized response remain in the bounded
  `pool_evaluation_queue` and rotate through later scans; pending pools are refreshed from the documented
  pool-by-address endpoint within the same 5 requests/minute budget, and rate-limited refreshes remain
  queued with an explicit defer reason. A scan with pending/deferred, refresh-failure, queue-limit, or
  overflow pools reports a partial status rather than clean completion. Refreshed observations append new
  snapshot versions with their own availability timestamps so later observations cannot change an earlier
  replay decision; queued/refreshed observations that are stale or unavailable fail closed to HOLD/REJECT.
- Provider status in the dashboard/API shows last success, last error, latest observation, record counts,
  source freshness, and a `LIVE_PROVIDER_DATA` vs `SYNTHETIC_FIXTURE` label; it never turns synthetic
  fixtures into live evidence.
- Solana RPC authority enrichment is optional and disabled by default with no default endpoint under the
  guarded `mint_authority_rpc` namespace; it makes a single read-only `getAccountInfo` POST per selected
  mint with no auth header/retry, keeps the raw URL in memory and persists/logs only the fixed safe provider
  label `configured_rpc` (never hostname, subdomain, path, query, userinfo or raw URL). Normal scanner and
  smoke mode cap optional lookups to the 12 selected evaluations and make zero lookups when disabled or for
  deferred/overflow pools. Token-2022 accounts with any unreviewed TLV extension remain UNKNOWN/HOLD, and
  RPC/JSON-RPC validation errors never become tradeable evidence.
- The default per-scan evaluation cap is 12; a full 20-pool `new_pools` page defers the remainder to the
  bounded queue for later scans rather than truncating or dropping it.
- The app has no authentication layer; non-loopback binding is refused, not exposed.
- Live-paper mode is paper-only and read-only: it never signs, broadcasts, or uses a wallet, and no
  live-data smoke test was run in this repository change (all automated tests use fixtures/MockTransport).
  The order quote source is optional and disabled by default; when enabled in live-paper mode, missing or
  untrustworthy quotes leave paper orders unfilled/UNKNOWN rather than filling from mid-price. Quotes are
  not executed trades or guaranteed fills, paper PnL is simulated, and nothing here is a profitability or
  real-money-readiness claim.
- No LLM, wallet, private key, exchange credential, or live execution path exists.
