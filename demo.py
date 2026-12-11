#!/usr/bin/env python3
"""Sentinel demo: offline replay of a recorded CoinGecko Analyst capture.

Runs with no API key and no network. Set COINGECKO_API_KEY to run live instead:
    COINGECKO_API_KEY=... python3 demo.py --live
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sentinel import CoinGeckoClient, TokenReport, diff_watchlist, evaluate_token, load_fixture_transport

SOL = "So11111111111111111111111111111111111111112"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "coingecko_analyst_sol_recorded.json"


def show(report: TokenReport) -> None:
    print(f"\n=== {report.symbol} ({report.mint[:8]}...) ===")
    print(f"Verdict: {report.overall_verdict}   Score: {report.score}/100   At: {report.generated_at_utc}")
    for flag in report.flags:
        print(f"  [{flag.verdict:11s}] {flag.rule:22s} {flag.detail}")
    print("Evidence ledger:")
    for e in report.evidence:
        print(f"  {e.metric:22s} {str(e.raw_value):>22s}  [{e.status}]  {e.endpoint}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Sentinel demo")
    parser.add_argument("--live", action="store_true", help="call the real CoinGecko Analyst API")
    parser.add_argument("--mint", default=SOL)
    args = parser.parse_args()

    if args.live:
        if not os.environ.get("COINGECKO_API_KEY"):
            raise SystemExit("--live needs COINGECKO_API_KEY in the environment")
        client = CoinGeckoClient(tier="analyst")
        print("Mode: LIVE CoinGecko Analyst API")
    else:
        client = CoinGeckoClient(api_key="", tier="analyst", transport=load_fixture_transport(FIXTURE))
        print("Mode: OFFLINE replay of fixtures/coingecko_analyst_sol_recorded.json")
        print("(real Analyst responses recorded 2026-12-11; lists trimmed for size)")

    report = evaluate_token(args.mint, client)
    show(report)

    print("\n--- Watchlist mode: same token, liquidity collapses (synthetic second reading) ---")
    state: dict = {}
    print("First reading alerts:", diff_watchlist(state, report))

    def rug_transport(url: str, _headers: dict):
        if "/top_holders" in url:
            return 200, {"data": {"attributes": {"holders": [{"percentage": 82.5}]}}}
        if "/search/pools" in url:
            return 200, {"data": []}
        if "/ohlcv/day" in url:
            return 200, {"data": {"attributes": {"ohlcv_list": [[0, 1.0, 1.0, 0.2, 0.2, 100]]}}}
        if "/pools" in url:
            return 200, {"data": [{"attributes": {"address": "PoolRug111", "reserve_in_usd": "4500.0"}}]}
        if "/tokens/" in url:
            return 200, {"data": {"attributes": {"symbol": "SOL", "fdv_usd": "900000", "volume_usd": {"h24": "1200.0"}}}}
        return 404, {"error": "not found"}

    rug = evaluate_token(args.mint, CoinGeckoClient(api_key="demo", tier="analyst", transport=rug_transport))
    show(rug)
    print("Watchlist alerts:", diff_watchlist(state, rug))


if __name__ == "__main__":
    main()
