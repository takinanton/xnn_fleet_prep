""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Optional

import pandas as pd
import numpy as np

from bot import xnn_core

log = logging.getLogger(__name__)

@dataclass
class Signal:

    coin: str
    tf: str
    side: str
    trigger_price: float
    entry_price: float
    sl_price: float
    tp1_price: float
    sl_dist_pct: float
    pivot_high: float
    pivot_low: float
    bar_ts: int
    atr14: float
    ema20: float
    f1_dist: float

@dataclass
class Position:

    coin: str
    tf: str
    entry_price: float
    sl_initial: float
    sl_current: float
    tp1_price: float
    size: float
    bar_entry_idx: int
    side: str = "long"
    tp1_hit: bool = False
    trail_sl: Optional[float] = None
    tp1_partial_done: bool = False

def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    ""
    df = df.copy()
    close = df["Close"]
    high = df["High"]
    low = df["Low"]

    df["ema20"] = close.ewm(span=20, adjust=False).mean()
    df["ema50"] = close.ewm(span=50, adjust=False).mean()

    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    df["atr14"] = tr.ewm(span=14, adjust=False).mean()

    return df

def _estimate_tick(price: float) -> float:
    ""
    if price <= 0:
        return 0.0001
    magnitude = 10 ** math.floor(math.log10(price))
    tick = magnitude * 0.0001
    return max(0.0001, min(tick, 0.01 * price))

_XNN_BASE: dict = {
    "emf": 34, "ems": 55,
    "ema_adaptive": False,
    "ema_adaptive_mode": "best",
    "ema_candidates": [[34, 55], [55, 89], [89, 144], [144, 233], [233, 377], [377, 610]],
    "ema_fit_window": 60, "ema_min_slope_atr": 0.5,
    "ema_fit_max_cross_frac": 0.05, "ema_fit_min_onesided": 0.70,
    "use_trend_gate": False,
    "slope_lookback": 20, "slope_thr": 0.30,
    "er_window": 20, "er_thr": 0.35,
    "sl_lookback": 10, "sl_atr_buf": 1.0,
    "min_sl_dist_pct": 0.005, "max_sl_dist_pct": 0.15,
    "exit_mode": "trail", "raw_rr_target": 1.618, "atr_mult": 5.0,
    "max_hold_bars": 0,
    "min_signal_idx": 1,
    "sig_min_gap_bars": 0,
    "sig_min_height_pct": 0.0,
    "sig_min_rally_pct": 0.02,
    "rs_top_frac": 0.0,
    "min_price": 0.0,
    "clean_lk": 0,
    "min_sep_pct": 0.0,
    "corr_touch_lk": 0,
    "slow_slope_lk": 0,
    "allow_long": True, "allow_short": False,
    "allow_ungated": True,
}

XNN_TF_CONFIG: dict = {

    "1d": {**_XNN_BASE,
           "ema_adaptive": True, "ema_adaptive_mode": "union",
           "corr_touch_lk": 10, "slow_slope_lk": 20, "sig_min_gap_bars": 2, "sl_lookback": 10,
           "min_sep_pct": 0.004, "clean_lk": 0, "ema_min_slope_atr": 1.25,
           "ema_fit_window": 60,
           "max_sl_dist_pct": xnn_core.TF_MAX_SL["1d"],
           "allow_long": True, "allow_short": False},
    "8h": {**_XNN_BASE,
           "ema_adaptive": True, "ema_adaptive_mode": "union",
           "corr_touch_lk": 30, "slow_slope_lk": 60, "sig_min_gap_bars": 6, "sl_lookback": 30,
           "min_sep_pct": 0.008, "clean_lk": 0, "ema_min_slope_atr": 1.25,
           "ema_fit_window": 180,
           "max_sl_dist_pct": xnn_core.TF_MAX_SL["8h"],
           "allow_long": True, "allow_short": False},
    "4h": {**_XNN_BASE,
           "ema_adaptive": False,
           "emf": 89, "ems": 144,
           "corr_touch_lk": 60, "slow_slope_lk": 120, "sig_min_gap_bars": 12, "sl_lookback": 60,
           "min_sep_pct": 0.0, "clean_lk": 20, "ema_min_slope_atr": 0.0,
           "ema_fit_window": 360,
           "max_sl_dist_pct": xnn_core.TF_MAX_SL["4h"],
           "allow_long": True, "allow_short": True},
}

for _tf, _cfg in XNN_TF_CONFIG.items():
    xnn_core.assert_canonical_gates(_cfg)

def _bar_ts_ms(df: pd.DataFrame, i: int) -> int:
    try:
        return int(df["time"].iloc[i].value // 10**6)
    except Exception:
        return 0

def _build_signal(df: pd.DataFrame, coin: str, tf: str, cfg: dict, res: dict) -> Signal:
    i = res["signal_idx"]
    k = int(cfg["sl_lookback"])
    entry = float(res["entry_price"])
    sl = float(res["sl_price"])
    side = res["side"]
    sl_dist = abs(entry - sl)
    rr = float(cfg.get("raw_rr_target", 1.618) or 1.618)
    tp1 = entry + rr * sl_dist if side == "long" else entry - rr * sl_dist
    meta = res.get("meta", {})
    return Signal(
        coin=coin,
        tf=tf,
        side=side,
        trigger_price=entry,
        entry_price=entry,
        sl_price=sl,
        tp1_price=tp1,
        sl_dist_pct=sl_dist / entry if entry > 0 else 0.0,
        pivot_high=float(df["High"].iloc[max(0, i - k):i + 1].max()),
        pivot_low=float(df["Low"].iloc[max(0, i - k):i + 1].min()),
        bar_ts=_bar_ts_ms(df, i),
        atr14=float(meta.get("atr14", 0.0)),
        ema20=float(meta.get("ema_fast_i", 0.0)),
        f1_dist=float(meta.get("count", 0)),
    )

def scan_for_signal(
    df: pd.DataFrame,
    coin: str,
    tf: str,
    zigzag_length: int,
    raw_rr_target: float,
    require_ema50_up: bool,
    f1_min_dist_ema20_atr: float,
    tf_max_sl: dict,
    min_sl_dist_pct: float,
    f2_min_rsi14: float = 0.0,
    f3_max_dollar_vol_usd: float = 0.0,
) -> Optional[Signal]:
    ""
    cfg = XNN_TF_CONFIG.get(tf)
    if cfg is None or not cfg.get("allow_long", True):
        return None
    if df is None or len(df) < int(cfg["ems"]) + 3:
        return None
    res = xnn_core.scan_signal(df, {**cfg, "allow_short": False})
    if res is None:
        return None
    sig = _build_signal(df, coin, tf, cfg, res)
    log.info("XNN LONG %s %s: close=%.6f sl=%.6f (%.2f%%) pair=%s count=%s",
             coin, tf, sig.entry_price, sig.sl_price, sig.sl_dist_pct * 100,
             res["meta"].get("pair"), res["meta"].get("count"))
    return sig

def scan_for_short_signal(
    df: pd.DataFrame,
    coin: str,
    tf: str,
    zigzag_length: int,
    raw_rr_target: float,
    require_ema50_down: bool,
    f1_min_dist_ema20_atr: float,
    tf_max_sl: dict,
    min_sl_dist_pct: float,
    f2_max_rsi14: float = 0.0,
    f3_max_dollar_vol_usd: float = 0.0,
) -> Optional[Signal]:
    ""
    cfg = XNN_TF_CONFIG.get(tf)
    if cfg is None or not cfg.get("allow_short", False):
        return None
    if df is None or len(df) < int(cfg["ems"]) + 3:
        return None
    res = xnn_core.scan_signal(df, {**cfg, "allow_long": False, "allow_short": True})
    if res is None:
        return None
    sig = _build_signal(df, coin, tf, cfg, res)
    log.info("XNN SHORT %s %s: close=%.6f sl=%.6f (%.2f%%) pair=%s count=%s",
             coin, tf, sig.entry_price, sig.sl_price, sig.sl_dist_pct * 100,
             res["meta"].get("pair"), res["meta"].get("count"))
    return sig

class PositionManager:
    ""

    def __init__(
        self,
        be_buffer_pct: float,
        vstop_pivot_window: int,
        max_run_r: float,
        vstop_buffer_pct: float,
        tp1_partial_frac: float = 0.5,
    ):
        self._be_buffer = be_buffer_pct
        self._vstop_window = vstop_pivot_window
        self._vstop_buffer = vstop_buffer_pct
        self._max_run_r = max_run_r
        self._tp1_frac = tp1_partial_frac

    def _structural_sl(self, pos: "Position", i: int, df: pd.DataFrame) -> Optional[float]:
        ""
        return xnn_core.trail_stop(df, i, self._vstop_window, self._vstop_buffer,
                                   side=pos.side, current_sl=pos.sl_current)

    def update_sl_on_new_bar(
        self,
        pos: Position,
        df: pd.DataFrame,
        enable_trail_after_tp: bool = True,
    ) -> tuple[Optional[float], Optional[str]]:
        ""
        if df.empty:
            return None, None
        i = len(df) - 1
        close_i = float(df["Close"].iloc[i])
        if pos.side == "long":
            sl_dist = pos.entry_price - pos.sl_initial
        else:
            sl_dist = pos.sl_initial - pos.entry_price
        if sl_dist <= 0:
            return None, None

        cur_r = ((close_i - pos.entry_price) if pos.side == "long"
                 else (pos.entry_price - close_i)) / sl_dist
        if cur_r >= self._max_run_r:
            log.info("MAX_RUN_R %s %s %s @ %.6f", pos.coin, pos.tf, pos.side, close_i)
            return None, "max_run_cap"

        cand = self._structural_sl(pos, i, df)
        new_sl = None
        if cand is not None:
            if pos.side == "long" and cand > pos.sl_current:
                pos.sl_current = cand
                pos.trail_sl = cand
                new_sl = cand
            elif pos.side == "short" and cand < pos.sl_current:
                pos.sl_current = cand
                pos.trail_sl = cand
                new_sl = cand
        return new_sl, None

    def apply_partial_be(self, pos: "Position") -> Optional[float]:
        ""
        if pos.side == "long":
            be = pos.entry_price * (1.0 - self._be_buffer)
            if be > pos.sl_current:
                pos.sl_current = be
                pos.trail_sl = be
                return be
        else:
            be = pos.entry_price * (1.0 + self._be_buffer)
            if be < pos.sl_current:
                pos.sl_current = be
                pos.trail_sl = be
                return be
        return None

    def check_sl_hit(
        self,
        pos: Position,
        df: pd.DataFrame,
        vstop_wick_check: bool,
    ) -> Optional[tuple[float, str]]:
        ""
        if df.empty:
            return None

        bar = df.iloc[-1]
        o = float(bar["Open"])
        h = float(bar["High"])
        l = float(bar["Low"])
        sl = pos.sl_current

        if pos.side == "long":
            if o < sl:
                return (o, "gap_through_sl")
            if vstop_wick_check and l <= sl:
                return (sl, "wick_sl")
        else:
            if o > sl:
                return (o, "gap_through_sl")
            if vstop_wick_check and h >= sl:
                return (sl, "wick_sl")

        return None
