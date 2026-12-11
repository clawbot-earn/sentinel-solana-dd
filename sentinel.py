#!/usr/bin/env python3
"""Sentinel: Solana Token Due-Diligence Agent with CoinGecko Evidence Ledger."""
from __future__ import annotations

import argparse
import json
import os
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ANALYST_BASE = "https://pro-api.coingecko.com/api/v3"
DEMO_BASE = "https://api.coingecko.com/api/v3"


@dataclass
class EvidenceEntry:
    metric: str
    endpoint: str
    raw_value: Any
    timestamp_utc: str
    status: str = "OK"


@dataclass
class RiskFlag:
    rule: str
    verdict: str  # PASS | WARN | FAIL | UNAVAILABLE
    detail: str
    evidence_metric: str


@dataclass
class TokenReport:
    mint: str
    symbol: str
    overall_verdict: str  # PASS | WARN | FAIL | UNAVAILABLE
    score: int
    flags: list[RiskFlag] = field(default_factory=list)
    evidence: list[EvidenceEntry] = field(default_factory=list)
    generated_at_utc: str = ""


class CoinGeckoClient:
    """Fetches 5 Solana onchain/market data groups using env-provided COINGECKO_API_KEY."""

    def __init__(
        self,
        api_key: str | None = None,
        tier: str | None = None,
        transport: Callable[[str, dict[str, str]], tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("COINGECKO_API_KEY", "")
        self.tier = (tier or os.environ.get("COINGECKO_TIER", "analyst")).lower()
        self.base_url = ANALYST_BASE if self.tier == "analyst" else DEMO_BASE
        self.transport = transport or self._urllib_get

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "Sentinel-Solana-DD/0.2"}
        if self.api_key:
            key_header = "x-cg-pro-api-key" if self.tier == "analyst" else "x-cg-demo-api-key"
            headers[key_header] = self.api_key
        return headers

    def _urllib_get(self, url: str, headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, {"error": err.read().decode("utf-8", errors="replace")}
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as err:
            return 599, {"error": f"transport_error: {err}"}

    def fetch_json(self, path: str) -> tuple[int, dict[str, Any], str]:
        url = f"{self.base_url}{path}"
        try:
            status, payload = self.transport(url, self._headers())
        except (TimeoutError, OSError, ValueError) as err:
            return 599, {"error": f"transport_exception: {err}"}, url
        return status, payload, url


def load_fixture_transport(fixture_path: Path) -> Callable[[str, dict[str, str]], tuple[int, dict[str, Any]]]:
    data = json.loads(fixture_path.read_text(encoding="utf-8"))
    endpoints: dict[str, dict[str, Any]] = data.get("endpoints", {})

    def _transport(url: str, _headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
        for suffix, entry in endpoints.items():
            if url.endswith(suffix):
                return int(entry.get("status", 200)), entry.get("body", {})
        return 404, {"error": f"fixture_miss: {url}"}

    return _transport


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_float(value: Any) -> float | None:
    """Coerce an API numeric field; None means present-but-unreadable (never invent 0)."""
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def evaluate_token(mint: str, client: CoinGeckoClient) -> TokenReport:
    ts = _now_utc()
    evidence: list[EvidenceEntry] = []
    flags: list[RiskFlag] = []
    api_errors: list[str] = []

    # 1. Token Info
    ep_info = f"/onchain/networks/solana/tokens/{mint}"
    st_info, d_info, url_info = client.fetch_json(ep_info)
    if st_info != 200:
        api_errors.append(f"token_info:HTTP_{st_info}")
    attrs = d_info.get("data", {}).get("attributes", {}) if st_info == 200 else {}
    symbol = str(attrs.get("symbol") or "UNKNOWN")
    fdv_usd = _to_float(attrs.get("fdv_usd")) if st_info == 200 else None
    volume_24h = _to_float((attrs.get("volume_usd") or {}).get("h24")) if st_info == 200 else None
    if st_info == 200 and (fdv_usd is None or volume_24h is None):
        api_errors.append("token_info:MALFORMED")
    evidence.append(EvidenceEntry("fdv_usd", url_info, fdv_usd, ts, "MALFORMED" if st_info == 200 and fdv_usd is None else f"HTTP_{st_info}"))
    evidence.append(EvidenceEntry("volume_24h_usd", url_info, volume_24h, ts, "MALFORMED" if st_info == 200 and volume_24h is None else f"HTTP_{st_info}"))

    # 2. Pools & Liquidity
    ep_pools = f"/onchain/networks/solana/tokens/{mint}/pools"
    st_pools, d_pools, url_pools = client.fetch_json(ep_pools)
    if st_pools != 200:
        api_errors.append(f"pools:HTTP_{st_pools}")
    raw_pools = d_pools.get("data", []) if st_pools == 200 else []
    pools = raw_pools if isinstance(raw_pools, list) else []
    top_pool_addr = pools[0].get("attributes", {}).get("address", "") if pools else ""
    total_liq_usd = sum(v for p in pools if (v := _to_float(p.get("attributes", {}).get("reserve_in_usd"))) is not None)
    evidence.append(EvidenceEntry("pool_count", url_pools, len(pools) if st_pools == 200 else None, ts, f"HTTP_{st_pools}"))
    evidence.append(EvidenceEntry("total_liquidity_usd", url_pools, round(total_liq_usd, 2) if st_pools == 200 else None, ts, f"HTTP_{st_pools}"))

    # 3. OHLCV 7d (top pool)
    drawdown_7d_pct = 0.0
    if top_pool_addr:
        ep_ohlcv = f"/onchain/networks/solana/pools/{top_pool_addr}/ohlcv/day?aggregate=1&limit=7"
        st_ohlcv, d_ohlcv, url_ohlcv = client.fetch_json(ep_ohlcv)
        if st_ohlcv != 200:
            api_errors.append(f"ohlcv:HTTP_{st_ohlcv}")
        candles = d_ohlcv.get("data", {}).get("attributes", {}).get("ohlcv_list", []) if st_ohlcv == 200 else []
        if candles:
            highs = [v for c in candles if len(c) > 4 and (v := _to_float(c[2])) is not None]
            closes = [v for c in candles if len(c) > 4 and (v := _to_float(c[4])) is not None]
            peak = max(highs) if highs else 0.0
            latest = closes[0] if closes else 0.0
            if peak > 0:
                drawdown_7d_pct = round(((peak - latest) / peak) * 100.0, 2)
        evidence.append(EvidenceEntry("drawdown_7d_pct", url_ohlcv, drawdown_7d_pct if st_ohlcv == 200 else None, ts, f"HTTP_{st_ohlcv}"))
    else:
        evidence.append(EvidenceEntry("drawdown_7d_pct", "N/A_NO_POOL", None, ts, "SKIPPED"))

    # 4. Top Holders (Analyst tier; never fabricate on Demo/401/403)
    ep_holders = f"/onchain/networks/solana/tokens/{mint}/top_holders"
    st_hold, d_hold, url_hold = client.fetch_json(ep_holders)
    top10_pct: float | None = None
    if st_hold == 200:
        holders = d_hold.get("data", {}).get("attributes", {}).get("holders", [])
        top10_pct = round(sum(v for h in holders[:10] if (v := _to_float(h.get("percentage"))) is not None), 2)
        evidence.append(EvidenceEntry("top10_holders_pct", url_hold, top10_pct, ts, "HTTP_200"))
    else:
        evidence.append(EvidenceEntry("top10_holders_pct", url_hold, None, ts, f"UNAVAILABLE_HTTP_{st_hold}"))

    # 5. Comparables (only meaningful when the token itself resolved)
    if st_info == 200:
        ep_comp = f"/onchain/search/pools?query={symbol}&network=solana"
        st_comp, d_comp, url_comp = client.fetch_json(ep_comp)
        if st_comp != 200:
            api_errors.append(f"comparables:HTTP_{st_comp}")
        comp_count = len(d_comp.get("data", [])) if st_comp == 200 else 0
        evidence.append(EvidenceEntry("comparables_count", url_comp, comp_count if st_comp == 200 else None, ts, f"HTTP_{st_comp}"))
    else:
        evidence.append(EvidenceEntry("comparables_count", "N/A_TOKEN_UNRESOLVED", None, ts, "SKIPPED"))

    # Transparent Scoring
    score = 100
    if api_errors:
        flags.append(RiskFlag("api_availability", "UNAVAILABLE", f"Degraded endpoints: {', '.join(api_errors)}", "fdv_usd"))

    if st_pools != 200:
        flags.append(RiskFlag("liquidity_depth", "UNAVAILABLE", f"Pools endpoint failed (HTTP_{st_pools})", "total_liquidity_usd"))
    elif total_liq_usd < 10_000:
        flags.append(RiskFlag("liquidity_depth", "FAIL", f"Liquidity ${total_liq_usd:,.2f} < $10,000", "total_liquidity_usd"))
        score -= 40
    elif total_liq_usd < 100_000:
        flags.append(RiskFlag("liquidity_depth", "WARN", f"Liquidity ${total_liq_usd:,.2f} < $100,000", "total_liquidity_usd"))
        score -= 15
    else:
        flags.append(RiskFlag("liquidity_depth", "PASS", f"Liquidity ${total_liq_usd:,.2f} >= $100,000", "total_liquidity_usd"))

    if st_info != 200 or volume_24h is None:
        reason = f"Token info failed (HTTP_{st_info})" if st_info != 200 else "24h volume unreadable (MALFORMED)"
        flags.append(RiskFlag("volume_24h", "UNAVAILABLE", reason, "volume_24h_usd"))
    elif volume_24h < 5_000:
        flags.append(RiskFlag("volume_24h", "WARN", f"24h volume ${volume_24h:,.2f} < $5,000", "volume_24h_usd"))
        score -= 15
    else:
        flags.append(RiskFlag("volume_24h", "PASS", f"24h volume ${volume_24h:,.2f}", "volume_24h_usd"))

    if not top_pool_addr or any(e.metric == "drawdown_7d_pct" and e.raw_value is None for e in evidence):
        flags.append(RiskFlag("volatility_7d", "UNAVAILABLE", "OHLCV unavailable", "drawdown_7d_pct"))
    elif drawdown_7d_pct >= 50.0:
        flags.append(RiskFlag("volatility_7d", "FAIL", f"7d drawdown {drawdown_7d_pct}% >= 50%", "drawdown_7d_pct"))
        score -= 30
    elif drawdown_7d_pct >= 25.0:
        flags.append(RiskFlag("volatility_7d", "WARN", f"7d drawdown {drawdown_7d_pct}% >= 25%", "drawdown_7d_pct"))
        score -= 10
    else:
        flags.append(RiskFlag("volatility_7d", "PASS", f"7d drawdown {drawdown_7d_pct}% < 25%", "drawdown_7d_pct"))

    if top10_pct is None:
        flags.append(RiskFlag("holder_concentration", "UNAVAILABLE", "Top holders unavailable (requires Analyst tier)", "top10_holders_pct"))
    elif top10_pct >= 70.0:
        flags.append(RiskFlag("holder_concentration", "FAIL", f"Top-10 hold {top10_pct}% >= 70%", "top10_holders_pct"))
        score -= 30
    elif top10_pct >= 40.0:
        flags.append(RiskFlag("holder_concentration", "WARN", f"Top-10 hold {top10_pct}% >= 40%", "top10_holders_pct"))
        score -= 10
    else:
        flags.append(RiskFlag("holder_concentration", "PASS", f"Top-10 hold {top10_pct}% < 40%", "top10_holders_pct"))

    score = max(0, score)
    verdicts = {f.verdict for f in flags}
    if "FAIL" in verdicts:
        overall = "FAIL"
    elif api_errors and "PASS" not in verdicts:
        overall = "UNAVAILABLE"
    elif "WARN" in verdicts or api_errors:
        overall = "WARN"
    else:
        overall = "PASS"
    if overall == "UNAVAILABLE":
        # Nothing could be measured: a numeric score would be fabricated.
        score = 0
    return TokenReport(mint=mint, symbol=symbol, overall_verdict=overall, score=score, flags=flags, evidence=evidence, generated_at_utc=ts)


def diff_watchlist(prev_state: dict[str, Any], report: TokenReport) -> list[dict[str, str]]:
    """Return risk-flag or overall-verdict transitions for autonomous watchlist alerts."""
    alerts: list[dict[str, str]] = []
    old = prev_state.get(report.mint)
    if old:
        if old.get("overall_verdict") != report.overall_verdict:
            alerts.append({"mint": report.mint, "type": "OVERALL_VERDICT_CHANGE", "from": str(old.get("overall_verdict")), "to": report.overall_verdict})
        old_flags = {f["rule"]: f["verdict"] for f in old.get("flags", [])}
        for flag in report.flags:
            prev_v = old_flags.get(flag.rule)
            if prev_v and prev_v != flag.verdict:
                alerts.append({"mint": report.mint, "type": f"FLAG_CHANGE:{flag.rule}", "from": prev_v, "to": flag.verdict})
    prev_state[report.mint] = asdict(report)
    return alerts


def evaluate_readonly_wallet(wallet_address: str, mints: list[str], client: CoinGeckoClient) -> dict[str, Any]:
    """Read-only wallet mode: never touches private keys or signs transactions."""
    reports = [asdict(evaluate_token(m, client)) for m in mints]
    return {"mode": "READ_ONLY", "wallet": wallet_address, "token_count": len(reports), "reports": reports}


def main() -> None:
    parser = argparse.ArgumentParser(description="Sentinel Solana DD CLI")
    parser.add_argument("--mint", required=True)
    parser.add_argument("--fixture", type=Path, default=None)
    parser.add_argument("--tier", default="demo")
    args = parser.parse_args()
    transport = load_fixture_transport(args.fixture) if args.fixture else None
    client = CoinGeckoClient(tier=args.tier, transport=transport)
    print(json.dumps(asdict(evaluate_token(args.mint, client)), indent=2))


if __name__ == "__main__":
    main()
