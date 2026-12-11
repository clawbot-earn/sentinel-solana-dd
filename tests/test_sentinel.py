#!/usr/bin/env python3
"""Offline unit tests & self-break suite for Sentinel using recorded CoinGecko fixtures."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sentinel import CoinGeckoClient, diff_watchlist, evaluate_readonly_wallet, evaluate_token, load_fixture_transport

FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "coingecko_demo_sample.json"
SOL_MINT = "So11111111111111111111111111111111111111112"


def _mock_transport(mode: str = "healthy"):
    def _transport(url: str, headers: dict[str, str]):
        if mode == "timeout":
            raise TimeoutError("simulated read timed out")
        if mode == "rate_limit":
            return 429, {"error": "rate limit exceeded"}
        if mode == "server_error":
            return 500, {"error": "internal server error"}
        if "/top_holders" in url:
            if mode == "demo_tier":
                return 403, {"error": "Analyst tier required"}
            if mode == "rug":
                return 200, {"data": {"attributes": {"holders": [{"percentage": 82.5}]}}}
            return 200, {"data": {"attributes": {"holders": [{"percentage": 12.0}, {"percentage": 8.0}]}}}
        if "/pools?" in url or "/search/pools" in url:
            return 200, {"data": [{"id": "comp1"}, {"id": "comp2"}]}
        if "/ohlcv/day" in url:
            if mode == "rug":
                return 200, {"data": {"attributes": {"ohlcv_list": [[0, 1.0, 1.0, 0.2, 0.2, 100]]}}}
            return 200, {"data": {"attributes": {"ohlcv_list": [[0, 1.0, 1.1, 0.9, 1.0, 1000]]}}}
        if "/pools" in url:
            liq = "4500.0" if mode == "rug" else "250000.0"
            return 200, {"data": [{"attributes": {"address": "PoolAddr111", "reserve_in_usd": liq}}]}
        if "/tokens/" in url:
            vol = "1200.0" if mode == "rug" else "85000.0"
            return 200, {"data": {"attributes": {"symbol": "SOLTEST", "fdv_usd": "1200000", "volume_usd": {"h24": vol}}}}
        return 404, {"error": "not found"}

    return _transport


class SentinelTests(unittest.TestCase):
    def test_healthy_token_passes_with_5_endpoint_evidence(self) -> None:
        client = CoinGeckoClient(api_key="test-key", tier="analyst", transport=_mock_transport("healthy"))
        rep = evaluate_token("MintHealthy111", client)
        self.assertEqual(rep.overall_verdict, "PASS")
        self.assertEqual(rep.score, 100)
        self.assertEqual({e.metric for e in rep.evidence}, {"fdv_usd", "volume_24h_usd", "pool_count", "total_liquidity_usd", "drawdown_7d_pct", "top10_holders_pct", "comparables_count"})

    def test_offline_recorded_fixture_file(self) -> None:
        client = CoinGeckoClient(api_key="", tier="demo", transport=load_fixture_transport(FIXTURE_PATH))
        rep = evaluate_token(SOL_MINT, client)
        self.assertEqual(rep.symbol, "SOL")
        self.assertEqual(rep.overall_verdict, "PASS")
        self.assertEqual(next(e for e in rep.evidence if e.metric == "top10_holders_pct").status, "UNAVAILABLE_HTTP_403")

    def test_watchlist_diff_emits_alert_on_verdict_drop(self) -> None:
        state: dict = {}
        rep1 = evaluate_token("MintWatch111", CoinGeckoClient(api_key="k", tier="analyst", transport=_mock_transport("healthy")))
        self.assertEqual(diff_watchlist(state, rep1), [])
        alerts = diff_watchlist(state, evaluate_token("MintWatch111", CoinGeckoClient(api_key="k", tier="analyst", transport=_mock_transport("rug"))))
        self.assertTrue(any(a["type"] == "OVERALL_VERDICT_CHANGE" and a["from"] == "PASS" and a["to"] == "FAIL" for a in alerts))

    def test_readonly_wallet_mode(self) -> None:
        res = evaluate_readonly_wallet("WalletPubKey111", ["MintA", "MintB"], CoinGeckoClient(api_key="k", tier="analyst", transport=_mock_transport("healthy")))
        self.assertEqual(res["mode"], "READ_ONLY")
        self.assertEqual(res["token_count"], 2)

    def test_self_break_timeout_rate_limit_500_and_missing_key(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            c_nokey = CoinGeckoClient(tier="demo", transport=_mock_transport("demo_tier"))
            self.assertNotIn("x-cg-demo-api-key", c_nokey._headers())
            self.assertNotIn("x-cg-pro-api-key", c_nokey._headers())
        for mode, code in [("timeout", "HTTP_599"), ("rate_limit", "HTTP_429"), ("server_error", "HTTP_500")]:
            rep = evaluate_token("MintErr111", CoinGeckoClient(api_key="k", tier="demo", transport=_mock_transport(mode)))
            self.assertEqual(rep.overall_verdict, "UNAVAILABLE")
            self.assertEqual(next(e for e in rep.evidence if e.metric == "fdv_usd").status, code)


RECORDED_FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "coingecko_analyst_sol_recorded.json"


class RecordedFixtureTests(unittest.TestCase):
    """Replay of a real CoinGecko Analyst capture (SOL, recorded live 2026-12-11)."""

    def test_recorded_sol_replay_warns_on_holder_concentration(self) -> None:
        client = CoinGeckoClient(api_key="", tier="analyst", transport=load_fixture_transport(RECORDED_FIXTURE_PATH))
        rep = evaluate_token(SOL_MINT, client)
        self.assertEqual(rep.symbol, "SOL")
        self.assertEqual(rep.overall_verdict, "WARN")
        self.assertEqual(rep.score, 90)
        top10 = next(e for e in rep.evidence if e.metric == "top10_holders_pct")
        self.assertEqual(top10.status, "HTTP_200")
        self.assertGreaterEqual(top10.raw_value, 40.0)

    def test_unresolved_token_scores_zero_and_skips_comparables(self) -> None:
        def _transport(url: str, headers: dict[str, str]):
            return 404, {"error": "not found"}

        rep = evaluate_token("FakeMint111", CoinGeckoClient(api_key="k", tier="analyst", transport=_transport))
        self.assertEqual(rep.overall_verdict, "UNAVAILABLE")
        self.assertEqual(rep.score, 0)
        comp = next(e for e in rep.evidence if e.metric == "comparables_count")
        self.assertEqual(comp.status, "SKIPPED")
        self.assertIsNone(comp.raw_value)

    def test_malformed_payload_does_not_crash(self) -> None:
        def _transport(url: str, headers: dict[str, str]):
            return 200, {"data": {"attributes": {"symbol": "BROKEN", "fdv_usd": "not-a-number"}}}

        rep = evaluate_token("MintBroken111", CoinGeckoClient(api_key="k", tier="analyst", transport=_transport))
        fdv = next(e for e in rep.evidence if e.metric == "fdv_usd")
        self.assertEqual(fdv.status, "MALFORMED")  # present but unreadable: never invented
        self.assertIsNone(fdv.raw_value)
        # volume_usd absent entirely -> treated as 0 reported volume -> WARN, not a crash
        vol_flag = next(f for f in rep.flags if f.rule == "volume_24h")
        self.assertEqual(vol_flag.verdict, "WARN")


if __name__ == "__main__":
    unittest.main(verbosity=2)
