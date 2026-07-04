""
from __future__ import annotations

import logging
import os
import time
from typing import Dict, Optional

import pandas as pd

from bot.config import Settings, TF_MS
from bot.strategy_xnn import (
    Signal, compute_indicators, scan_for_signal, scan_for_short_signal,
)
from bot.universe import AssetTier

log = logging.getLogger(__name__)

SCAN_CANDLES_LIMIT = int(os.getenv("SCAN_CANDLES_LIMIT", "300"))

class Scanner:
    ""

    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self._last_bar_ts: Dict[str, int] = {}

        self._depth_warned: set = set()

    def _current_bar_start_ms(self, tf: str) -> int:
        ms = TF_MS.get(tf, 3_600_000)
        now_ms = int(time.time() * 1000)
        return (now_ms // ms) * ms

    def _prev_bar_start_ms(self, tf: str) -> int:
        ms = TF_MS.get(tf, 3_600_000)
        now_ms = int(time.time() * 1000)
        current_bar = (now_ms // ms) * ms
        return current_bar - ms

    def new_bar_closed(self, tf: str) -> bool:
        prev_bar = self._prev_bar_start_ms(tf)
        last_seen = self._last_bar_ts.get(tf, 0)
        if prev_bar > last_seen:
            self._last_bar_ts[tf] = prev_bar
            log.debug("New bar closed: tf=%s bar_start_ms=%d", tf, prev_bar)
            return True
        return False

    @staticmethod
    def _df_last_ts_ms(df) -> int:
        ""
        try:
            return int(pd.Timestamp(df["time"].iloc[-1]).value // 10**6)
        except Exception:
            return 0

    def bar_age_sec(self, tf: str) -> float:
        ms = TF_MS.get(tf, 3_600_000)
        now_ms = int(time.time() * 1000)
        current_bar_start = (now_ms // ms) * ms
        return (now_ms - current_bar_start) / 1000.0

    def scan_all_coins(
        self,
        coins: list[AssetTier],
        client,
        open_positions: dict,
        no_long_symbols: set | None = None,
    ) -> list[Signal]:
        ""
        signals: list[Signal] = []
        s = self.cfg
        no_long = no_long_symbols or set()

        all_scan_tfs = sorted(set(s.working_tfs) | set(s.short_enabled_tfs))

        for tf in all_scan_tfs:
            if not self.new_bar_closed(tf):
                continue

            age_sec = self.bar_age_sec(tf)
            gate = s.bar_age_gate_for(tf)
            if age_sec > gate:
                log.warning("Bar too stale for %s: age=%.0fs > %ds — skip scan", tf, age_sec, gate)
                continue

            long_enabled = (tf in s.working_tfs)
            short_enabled = s.short_enabled_for(tf)
            long_filters = s.get_tf_filters(tf) if long_enabled else None
            short_filters = s.get_tf_short_filters(tf) if short_enabled else None

            log.info(
                "Scanning %d coins tf=%s age=%.0fs LONG[%s] SHORT[%s]",
                len(coins), tf, age_sec,
                f"f1={long_filters.f1:.2f} f2={long_filters.f2:.1f} f3={long_filters.f3:.0f}"
                if long_enabled else "DISABLED",
                f"f1={short_filters.f1:.2f} f2={short_filters.f2:.1f} f3={short_filters.f3:.0f}"
                if short_enabled else "DISABLED",
            )

            for asset in coins:
                sym = asset.symbol

                if sym in open_positions:
                    log.debug(
                        "Cross-side skip %s %s: position open side=%s tf=%s",
                        sym, tf,
                        getattr(open_positions[sym], "side", "?"),
                        open_positions[sym].tf,
                    )
                    continue

                try:
                    df = client.candles(sym, tf, limit=SCAN_CANDLES_LIMIT)
                except Exception as e:
                    log.warning("candles(%s, %s) failed: %s", sym, tf, e)
                    continue
                if df is None or len(df) < 100:
                    continue

                if SCAN_CANDLES_LIMIT >= 3000 and len(df) < min(SCAN_CANDLES_LIMIT, 700):
                    if (sym, tf) not in self._depth_warned:
                        self._depth_warned.add((sym, tf))
                        log.warning(
                            "CANDLE DEPTH %s %s: %d bars served < %d requested — "
                            "server-side /kline cap? 610-EMA + seed-residual parity "
                            "vs bt AT RISK",
                            sym, tf, len(df), SCAN_CANDLES_LIMIT,
                        )

                _expected_ts = self._last_bar_ts.get(tf, 0)
                _last_ts = self._df_last_ts_ms(df)
                if _expected_ts and _last_ts and _last_ts < _expected_ts:
                    if hasattr(client, "invalidate_candles_cache"):
                        client.invalidate_candles_cache(sym, tf)
                        try:
                            df = client.candles(sym, tf, limit=SCAN_CANDLES_LIMIT)
                        except Exception as e:
                            log.warning("fresh refetch candles(%s, %s) failed: %s", sym, tf, e)
                            continue
                        _last_ts = self._df_last_ts_ms(df)
                    if df is None or len(df) < 100 or (_last_ts and _last_ts < _expected_ts):
                        log.warning(
                            "STALE candles %s %s: last closed bar %s < expected %s "
                            "after forced refetch — skipping this bar (parity guard)",
                            sym, tf, _last_ts, _expected_ts,
                        )
                        continue

                try:
                    df = compute_indicators(df)
                except Exception as e:
                    log.warning("compute_indicators(%s, %s) failed: %s", sym, tf, e)
                    continue

                if long_enabled and sym not in no_long:
                    long_sig = scan_for_signal(
                        df=df, coin=sym, tf=tf,
                        zigzag_length=s.zigzag_raw_length,
                        raw_rr_target=s.raw_rr_target,
                        require_ema50_up=s.require_ema50_up,
                        f1_min_dist_ema20_atr=long_filters.f1,
                        f2_min_rsi14=long_filters.f2,
                        f3_max_dollar_vol_usd=long_filters.f3,
                        tf_max_sl=s.tf_max_sl,
                        min_sl_dist_pct=s.min_sl_dist_pct,
                    )
                    if long_sig is not None:
                        log.info(
                            "SIGNAL LONG %s %s: trig=%.6f sl=%.6f tp1=%.6f f1=%.2f",
                            sym, tf, long_sig.trigger_price, long_sig.sl_price,
                            long_sig.tp1_price, long_sig.f1_dist,
                        )
                        signals.append(long_sig)
                        continue

                if not short_enabled:
                    continue
                short_sig = scan_for_short_signal(
                    df=df, coin=sym, tf=tf,
                    zigzag_length=s.zigzag_raw_length,
                    raw_rr_target=s.raw_rr_target,
                    require_ema50_down=s.require_ema50_down,
                    f1_min_dist_ema20_atr=short_filters.f1,
                    f2_max_rsi14=short_filters.f2,
                    f3_max_dollar_vol_usd=short_filters.f3,
                    tf_max_sl=s.tf_max_sl,
                    min_sl_dist_pct=s.min_sl_dist_pct,
                )
                if short_sig is not None:
                    log.info(
                        "SIGNAL SHORT %s %s: trig=%.6f sl=%.6f tp1=%.6f f1=%.2f",
                        sym, tf, short_sig.trigger_price, short_sig.sl_price,
                        short_sig.tp1_price, short_sig.f1_dist,
                    )
                    signals.append(short_sig)

        return signals
