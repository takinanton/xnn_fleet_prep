""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

@dataclass(frozen=True)
class LiquidityProfile:
    ""
    coin: str
    avg_1h_vol_usd: float
    spread_pct: float
    depth_top20_usd: float
    pct_traded_60min: float = 1.0

@dataclass(frozen=True)
class LiquiditySnapshot:
    ""
    generated_at_utc: str
    coins: dict[str, LiquidityProfile]
    path: Path
    mtime_unix: float
    age_seconds: float

    def get(self, coin: str) -> Optional[LiquidityProfile]:
        return self.coins.get(coin)

def load_snapshot(path: Path) -> Optional[LiquiditySnapshot]:
    ""
    if not path.exists():
        log.warning("Liquidity snapshot not found at %s", path)
        return None
    try:
        mtime = path.stat().st_mtime
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        log.error("Failed to read liquidity snapshot at %s: %s", path, e)
        return None

    coins_raw = raw.get("coins", {}) or {}
    profiles: dict[str, LiquidityProfile] = {}
    for sym, p in coins_raw.items():
        try:
            profiles[sym] = LiquidityProfile(
                coin=sym,
                avg_1h_vol_usd=float(p.get("avg_1h_vol_usd", 0.0) or 0.0),
                spread_pct=float(p.get("spread_pct", 0.0) or 0.0),
                depth_top20_usd=float(p.get("depth_top20_usd", 0.0) or 0.0),
                pct_traded_60min=float(p.get("pct_traded_60min", 1.0) or 1.0),
            )
        except (TypeError, ValueError) as e:
            log.warning("Snapshot parse skip %s: %s", sym, e)
            continue

    age_seconds = max(0.0, time.time() - mtime)
    snap = LiquiditySnapshot(
        generated_at_utc=str(raw.get("generated_at_utc", "")),
        coins=profiles,
        path=path,
        mtime_unix=mtime,
        age_seconds=age_seconds,
    )
    log.info(
        "Liquidity snapshot loaded: %d coins, generated_at=%s, age=%.1fh",
        len(profiles), snap.generated_at_utc, age_seconds / 3600.0,
    )
    return snap

class SnapshotHolder:
    ""

    _INLINE_RETRY_COOLDOWN_SEC: float = 600.0

    def __init__(self, initial: Optional[LiquiditySnapshot] = None) -> None:
        self._snap: Optional[LiquiditySnapshot] = initial
        self._lock = threading.Lock()
        self._inline_attempts: dict[str, float] = {}

    def current(self) -> Optional[LiquiditySnapshot]:
        with self._lock:
            return self._snap

    def set(self, snap: Optional[LiquiditySnapshot]) -> None:
        with self._lock:
            self._snap = snap

    def maybe_reload(self, path: Path) -> bool:
        ""
        if not path.exists():
            return False
        try:
            current_mtime = path.stat().st_mtime
        except OSError:
            return False
        with self._lock:
            old_mtime = self._snap.mtime_unix if self._snap is not None else 0.0
            if current_mtime <= old_mtime:
                return False
        new_snap = load_snapshot(path)
        if new_snap is None:
            return False
        with self._lock:
            self._snap = new_snap
        log.info(
            "Snapshot reloaded from disk: %d coins, generated_at=%s",
            len(new_snap.coins), new_snap.generated_at_utc,
        )
        return True

    def fetch_inline(self, coin: str, fetch_callable) -> Optional[LiquidityProfile]:
        ""
        now = time.time()
        with self._lock:
            snap = self._snap
            if snap is not None and coin in snap.coins:
                return snap.coins[coin]
            last_attempt = self._inline_attempts.get(coin, 0.0)
            if (now - last_attempt) < self._INLINE_RETRY_COOLDOWN_SEC:
                return None
            self._inline_attempts[coin] = now

        try:
            profile = fetch_callable()
        except Exception as e:
            log.warning("inline liquidity fetch failed for %s: %s", coin, e)
            return None
        if profile is None:
            log.info("inline liquidity fetch returned no data for %s", coin)
            return None

        with self._lock:
            if self._snap is not None:

                self._snap.coins[coin] = profile
        log.info(
            "inline liquidity patched %s into snapshot: avg_1h_vol_usd=$%.0f",
            coin, profile.avg_1h_vol_usd,
        )
        return profile
