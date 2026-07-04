""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from dataclasses import dataclass
from typing import Optional

import requests

from bot.config import FX_EXCLUDE, settings

log = logging.getLogger(__name__)

_SYMBOL_EXCLUDE: frozenset[str] = frozenset(
    s.strip().upper() for s in os.getenv("UNIVERSE_SYMBOL_EXCLUDE", "").split(",") if s.strip()
)

_INFO_URL = "https://api.pacifica.fi/api/v1/info"
_PRICES_URL = "https://api.pacifica.fi/api/v1/info/prices"
_REQUEST_TIMEOUT_SEC = 15

_TIER1_BARE: frozenset[str] = frozenset({
    "BTC", "ETH", "SOL", "XRP", "DOGE",
    "BNB", "AVAX", "ADA", "LINK", "HYPE",
    "SUI", "PEPE", "WIF", "TRX",
})

@dataclass
class AssetTier:
    symbol: str
    tier: int
    vol_24h_usd: float
    note: str

class UniverseLoader:
    def __init__(self) -> None:
        self._cache: Optional[list[AssetTier]] = None
        self._cache_ts: float = 0.0

    def load(self, force_refresh: bool = False) -> list[AssetTier]:
        refresh_interval_sec = settings.universe_refresh_min * 60
        age = time.time() - self._cache_ts
        if not force_refresh and self._cache is not None and age < refresh_interval_sec:
            return self._cache
        result = _fetch_and_filter()
        self._cache = result
        self._cache_ts = time.time()
        return result

_loader = UniverseLoader()

def load_universe(force_refresh: bool = False) -> list[AssetTier]:
    ""
    return _loader.load(force_refresh=force_refresh)

def _fetch_and_filter() -> list[AssetTier]:
    ""
    log.info("Fetching Pacifica universe from %s", _INFO_URL)

    try:
        resp = requests.get(_INFO_URL, timeout=_REQUEST_TIMEOUT_SEC)
        resp.raise_for_status()
        body = resp.json()
    except Exception as e:
        raise RuntimeError(
            f"Pacifica /info fetch FAILED — cannot determine tradeable markets. {e}"
        ) from e
    markets_raw = body.get("data") if isinstance(body, dict) else body
    if not markets_raw:
        raise RuntimeError(f"Pacifica /info returned empty list from {_INFO_URL}")

    try:
        pr = requests.get(_PRICES_URL, timeout=_REQUEST_TIMEOUT_SEC)
        pr.raise_for_status()
        prices_body = pr.json()
        prices = prices_body.get("data") if isinstance(prices_body, dict) else prices_body
        prices = prices or []
    except Exception as e:
        log.warning("Pacifica /info/prices fetch failed — proceeding with 0 vols: %s", e)
        prices = []

    vol_by_sym: dict[str, float] = {}
    for p in prices:
        sym = p.get("symbol")
        if not sym:
            continue
        try:
            vol_by_sym[sym] = float(p.get("volume_24h", 0) or 0)
        except (TypeError, ValueError):
            vol_by_sym[sym] = 0.0

    result: list[AssetTier] = []
    skipped_inactive = 0
    skipped_vol = 0
    skipped_fx = 0

    for m in markets_raw:
        sym = str(m.get("symbol") or "")
        if not sym:
            continue

        active = m.get("is_active", m.get("isActive", m.get("status", "active")))
        if active is False or str(active).lower() in ("false", "inactive", "delisted"):
            skipped_inactive += 1
            continue

        if sym in FX_EXCLUDE:
            skipped_fx += 1
            continue

        if sym.upper() in _SYMBOL_EXCLUDE:
            skipped_fx += 1
            log.info("UNIVERSE skip %s: UNIVERSE_SYMBOL_EXCLUDE", sym)
            continue

        vol_24h = vol_by_sym.get(sym, 0.0)
        if vol_24h < settings.universe_min_vol_usd_24h:
            skipped_vol += 1
            log.debug("UNIVERSE skip %s: vol_24h=$%.0f < $%.0f",
                      sym, vol_24h, settings.universe_min_vol_usd_24h)
            continue

        tier = 1 if sym in _TIER1_BARE else 2
        result.append(AssetTier(symbol=sym, tier=tier,
                                vol_24h_usd=vol_24h, note="api_active"))

    result.sort(key=lambda a: (a.tier, -a.vol_24h_usd))

    top_n = settings.universe_top_n
    if top_n > 0 and len(result) > top_n:
        log.info("Universe capped: %d → %d (UNIVERSE_TOP_N=%d)", len(result), top_n, top_n)
        result = result[:top_n]

    log.info(
        "Pacifica universe: %d tradeable (TIER1=%d TIER2=%d | skipped: inactive=%d vol=%d fx=%d)",
        len(result),
        sum(1 for a in result if a.tier == 1),
        sum(1 for a in result if a.tier == 2),
        skipped_inactive, skipped_vol, skipped_fx,
    )

    if not result:
        raise RuntimeError(
            f"Pacifica universe: 0 tradeable markets after filtering. "
            f"Check UNIVERSE_MIN_VOL_USD_24H={settings.universe_min_vol_usd_24h:.0f}"
        )
    return result

def print_universe() -> None:
    logging.basicConfig(level=logging.INFO)
    assets = load_universe(force_refresh=True)
    print(f"\n{'Symbol':<16} {'Tier':<6} {'24h Vol USD':>14}  Note")
    print("-" * 55)
    for a in assets:
        print(f"{a.symbol:<16} {a.tier:<6} {a.vol_24h_usd:>14,.0f}  {a.note}")
    print(f"\nTotal: {len(assets)} symbols")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Pacifica universe loader")
    parser.add_argument("--print", action="store_true", help="Print universe and exit")
    args = parser.parse_args()
    print_universe()
