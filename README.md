# Sentinel — Solana Token Due-Diligence Agent

Sentinel checks a Solana token before you trust it with money. It pulls five
groups of onchain/market data from CoinGecko, runs four transparent risk rules,
and returns a verdict (PASS / WARN / FAIL / UNAVAILABLE) with a 0–100 score and
a full evidence ledger: every number in the report carries the exact endpoint
it came from, the raw value, a UTC timestamp, and the HTTP status. If data
cannot be fetched, Sentinel says so — it never invents a number to fill the gap.

## Why this exists

Token due diligence is usually a pile of open tabs: a DEX screener for
liquidity, an explorer for holders, a chart for drawdown, and a gut feeling at
the end. The numbers rarely get written down, so nobody can audit the decision
later. Sentinel turns that ritual into one command whose output can be
replayed, diffed, and checked. It is built to be run by an agent on a schedule:
the watchlist mode compares each new reading against the previous one and emits
an alert only when a verdict actually changes.

## Quick start

Requires Python 3.10+. No third-party packages — standard library only.

```bash
# Offline demo (no key, no network): replays a real CoinGecko Analyst
# capture of SOL recorded on 2026-12-11
python3 demo.py

# Live run against the CoinGecko Analyst API
COINGECKO_API_KEY=<your key> python3 demo.py --live
COINGECKO_API_KEY=<your key> python3 sentinel.py --mint So11111111111111111111111111111111111111112 --tier analyst

# Tests (fully offline)
python3 -m unittest discover -s tests -v
```

`sentinel.py` prints the full report as JSON. `--fixture <path>` swaps the
network for a recorded fixture file, which is how the test suite and the demo
run deterministically.

## What it checks

| Rule | Data | FAIL | WARN |
| --- | --- | --- | --- |
| `liquidity_depth` | Sum of `reserve_in_usd` across the token's pools | < $10,000 (−40) | < $100,000 (−15) |
| `volume_24h` | 24h USD volume from token info | — | < $5,000 (−15) |
| `volatility_7d` | 7-day drawdown from top-pool daily OHLCV | ≥ 50% (−30) | ≥ 25% (−10) |
| `holder_concentration` | Combined share of the top-10 holders (Analyst tier) | ≥ 70% (−30) | ≥ 40% (−10) |

Score starts at 100 and loses the points shown. Overall verdict: any FAIL →
FAIL; endpoints down with no passing rule → UNAVAILABLE (score reported as 0,
because a score for unmeasured data would be fabricated); any WARN or partial
API failure → WARN; otherwise PASS.

Data groups fetched per token: token info (FDV, 24h volume), pools and total
liquidity, 7-day OHLCV on the top pool, top holders, and comparable pools.

## Modes

- **Single token** — `evaluate_token(mint, client)` or the CLI above.
- **Watchlist** — `diff_watchlist(state, report)` stores each report and
  returns alerts (`OVERALL_VERDICT_CHANGE`, `FLAG_CHANGE:<rule>`) when a
  verdict moves between readings. Designed for scheduled agent runs.
- **Read-only wallet** — `evaluate_readonly_wallet(wallet, mints, client)`
  evaluates a list of mints for a wallet address. It never touches private
  keys and never signs anything.

## Evidence discipline

- Every metric is recorded as `{metric, endpoint, raw_value, timestamp_utc,
  status}` before any rule runs on it.
- A failed endpoint yields `raw_value: null` and a status like `HTTP_404`,
  `HTTP_429`, `HTTP_599` (transport failure), or `UNAVAILABLE_HTTP_403` for
  tier-gated data. Rules that depend on it report UNAVAILABLE instead of
  guessing.
- A present-but-unreadable numeric field (e.g. `"fdv_usd": "not-a-number"`)
  is marked `MALFORMED` with a null value. An absent numeric field counts as
  0 reported value, which is the conservative reading for volume/liquidity.
- Holder concentration needs the CoinGecko Analyst tier. On the demo tier the
  endpoint returns 403 and the rule reports UNAVAILABLE — Sentinel will not
  estimate holder share from other data.
- Comparables are only fetched after the token itself resolves, so a fake
  mint cannot produce a misleading "20 comparable pools" line.

## Example (live, 2026-12-11)

SOL (`So111...112`) on the Analyst API: **WARN, score 90**. Liquidity across
20 pools $5.85B (PASS), 24h volume $2.09B (PASS), 7-day drawdown 7.52% (PASS),
top-10 holders 59.61% (WARN — above the 40% concentration line). USDC and BONK
also came back WARN 90 on holder concentration (42.13% and 40.41%). A
nonexistent mint returns UNAVAILABLE with per-endpoint HTTP_404 evidence, and
running without a key returns UNAVAILABLE with HTTP_401 evidence — no crash,
no invented numbers in either case.

## Architecture

```
sentinel.py   CoinGeckoClient (injectable transport) + evaluate_token +
              diff_watchlist + evaluate_readonly_wallet + CLI
demo.py       Offline replay demo + watchlist transition demo
tests/        8 offline unit tests: healthy pass, recorded-fixture replay,
              watchlist alerts, read-only wallet, self-break (timeout / 429 /
              500 / missing key), unresolved token, malformed payload
fixtures/     coingecko_analyst_sol_recorded.json — real Analyst responses
              recorded 2026-12-11 (pool/holder/comparable lists trimmed to
              5/10/5 entries for size; values untouched)
              coingecko_demo_sample.json — small hand-written demo-tier sample
```

The transport is a plain callable `(url, headers) -> (status, payload)`, so
tests, fixtures, and the live client all exercise the same code path. The API
key is read from the `COINGECKO_API_KEY` environment variable and sent as
`x-cg-pro-api-key` (Analyst) or `x-cg-demo-api-key` (demo); it is never
hardcoded or logged.

## Limits, honestly

- Thresholds ($10k/$100k liquidity, 40%/70% holder share, 25%/50% drawdown)
  are heuristics chosen for memecoin-style risk, not calibrated probabilities.
  SOL itself trips the holder WARN — treat WARN as "look closer", not "scam".
- Drawdown uses the top pool only and 7 daily candles; a token that migrated
  pools mid-week can look calmer or wilder than it is.
- Liquidity sums `reserve_in_usd` over the pools the API returns (20 for
  SOL); very fragmented tokens may have pools beyond the first page.
- Holder data is Analyst-tier only, and percentages are as reported by
  CoinGecko — Sentinel does not independently verify holder balances onchain.
- This is a screening tool. It does not check mint/freeze authority, LP lock
  status, or contract code, and a PASS is not investment advice.

## How CoinGecko API is used

CoinGecko is the only data source and the core of the product. For each token
Sentinel calls the CoinGecko onchain API (network `solana`) for five data
groups: token info (FDV, 24h volume), token pools and total liquidity
(`reserve_in_usd`), 7-day OHLCV on the top pool, top-10 holder share
(Analyst tier), and comparable pools. Every value that reaches a rule is
first written to the evidence ledger with its endpoint URL, raw value, UTC
timestamp, and HTTP status, so a verdict can be audited back to the exact
CoinGecko response it came from. Data: CoinGecko API, attributed per the
CoinGecko attribution guide.

## How Solana is used

Sentinel works on Solana onchain data end to end: the input is a Solana mint
address, pools/liquidity/OHLCV/holders are the token's Solana DEX pools and
holder distribution as indexed by CoinGecko's `solana` network, and the
read-only wallet mode evaluates the Solana mints held by a given Solana
wallet address. It never requests keys and never signs transactions — the
FAQ for this track allows agents that do not trade.

## Built during the hackathon

Sentinel was built from scratch during the Long Tail hackathon (10–11 Dec
2026): the CoinGecko client, the four risk rules, the evidence ledger,
watchlist diffing, read-only wallet mode, the offline fixture replay, the
8-test suite, and the demo video are all new work for this submission. No
pre-existing project was reused.

## Screenshots

![Sentinel demo — verdict and evidence ledger](screenshots/demo-20.png)
![Sentinel demo — live SOL run](screenshots/demo-55.png)
![Sentinel demo — watchlist alert](screenshots/demo-90.png)

Frames from the 105-second demo video submitted with this entry.

## License

MIT. Data: CoinGecko API (Analyst tier for live runs). Built for the Superteam
Earn "Long Tail" bounty, AI Agents track.
