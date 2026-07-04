""
from __future__ import annotations

import argparse
import logging
import sys
import time
from dataclasses import dataclass
from typing import Optional

import requests

from bot.config import FX_EXCLUDE, settings

log = logging.getLogger(__name__)

_MARKETS_URL = "https://api.starknet.extended.exchange/api/v1/info/markets"
_REQUEST_TIMEOUT_SEC = 15

import os as _os
UNIVERSE_CRYPTO_ONLY: bool = _os.getenv("UNIVERSE_CRYPTO_ONLY", "").strip().lower() in ("1", "true", "yes", "on")
UNIVERSE_SYMBOL_EXCLUDE: frozenset = frozenset(
    s.strip() for s in _os.getenv("UNIVERSE_SYMBOL_EXCLUDE", "").split(",") if s.strip()
)

_TIER1_BARE: frozenset[str] = frozenset({
    "BTC", "ETH", "SOL", "XRP", "DOGE",
    "BNB", "AVAX", "ADA", "LINK", "UNI",
})

@dataclass
class AssetTier:
    symbol: str
    tier: int
    vol_24h_usd: float
    note: str
    is_crypto: bool = True

class UniverseLoader:
    ""

    def __init__(self) -> None:
        self._cache: Optional[list[AssetTier]] = None
        self._cache_ts: float = 0.0

    def load(self, force_refresh: bool = False) -> list[AssetTier]:
        ""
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
    log.info("Fetching Extended universe from %s", _MARKETS_URL)
    try:
        resp = requests.get(_MARKETS_URL, timeout=_REQUEST_TIMEOUT_SEC)
        resp.raise_for_status()
        markets_raw = resp.json()
    except Exception as e:

        raise RuntimeError(
            f"Extended universe fetch FAILED — cannot determine tradeable markets. "
            f"Bot should not trade with unknown universe. Error: {e}"
        ) from e

    if not isinstance(markets_raw, list):

        if isinstance(markets_raw, dict):
            markets_raw = (
                markets_raw.get("data")
                or markets_raw.get("markets")
                or markets_raw.get("result")
                or []
            )
    if not markets_raw:
        raise RuntimeError(
            f"Extended universe API returned empty list from {_MARKETS_URL} — "
            f"check endpoint or network"
        )

    result: list[AssetTier] = []
    skipped_inactive = 0
    skipped_vol = 0
    skipped_fx = 0

    for m in markets_raw:
        name = str(m.get("name") or m.get("market") or "")
        if not name:
            continue

        active = m.get("active", True)
        if active is False or str(active).lower() == "false":
            skipped_inactive += 1
            continue

        if name.endswith("-USD"):
            bare = name[:-4]
        else:
            bare = name

        if bare in FX_EXCLUDE or name in FX_EXCLUDE:
            skipped_fx += 1
            continue

        if bare in UNIVERSE_SYMBOL_EXCLUDE or name in UNIVERSE_SYMBOL_EXCLUDE:
            skipped_fx += 1
            continue

        stats = m.get("marketStats") or m.get("market_stats") or m.get("stats") or {}
        vol_str = (
            stats.get("dailyVolume")
            or stats.get("daily_volume")
            or stats.get("volume24h")
            or m.get("dailyVolume")
            or "0"
        )
        try:
            vol_24h = float(vol_str) if vol_str else 0.0
        except (ValueError, TypeError):
            vol_24h = 0.0

        if vol_24h < settings.universe_min_vol_usd_24h:
            skipped_vol += 1
            log.debug("UNIVERSE skip %s: vol_24h=$%.0f < $%.0f", bare, vol_24h, settings.universe_min_vol_usd_24h)
            continue

        tier = 1 if bare in _TIER1_BARE else 2
        category = str(m.get("category") or "")
        is_crypto = category.strip().lower() == "crypto"

        if UNIVERSE_CRYPTO_ONLY and not is_crypto:
            skipped_fx += 1
            continue
        result.append(AssetTier(symbol=bare, tier=tier, vol_24h_usd=vol_24h, note=f"api_active", is_crypto=is_crypto))

    result.sort(key=lambda a: (a.tier, -a.vol_24h_usd))

    top_n = settings.universe_top_n
    if top_n > 0 and len(result) > top_n:
        log.info(
            "Universe capped: %d → %d (UNIVERSE_TOP_N=%d)",
            len(result), top_n, top_n,
        )
        result = result[:top_n]

    log.info(
        "Universe loaded: %d tradeable (TIER1=%d TIER2=%d | skipped: inactive=%d vol=%d fx=%d)",
        len(result),
        sum(1 for a in result if a.tier == 1),
        sum(1 for a in result if a.tier == 2),
        skipped_inactive, skipped_vol, skipped_fx,
    )

    if not result:
        raise RuntimeError(
            f"Extended universe: 0 tradeable markets after filtering. "
            f"Check UNIVERSE_MIN_VOL_USD_24H={settings.universe_min_vol_usd_24h:.0f} and API response."
        )

    return result

def print_universe() -> None:
    ""
    logging.basicConfig(level=logging.INFO)
    assets = load_universe(force_refresh=True)
    print(f"\n{'Symbol':<16} {'Tier':<6} {'24h Vol USD':>14}  Note")
    print("-" * 55)
    for a in assets:
        print(f"{a.symbol:<16} {a.tier:<6} {a.vol_24h_usd:>14,.0f}  {a.note}")
    print(f"\nTotal: {len(assets)} symbols")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Extended universe loader")
    parser.add_argument("--print", action="store_true", help="Print universe and exit")
    args = parser.parse_args()
    if args.print:
        print_universe()
    else:
        print_universe()
