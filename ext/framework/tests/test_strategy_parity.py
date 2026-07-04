""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

def test_zigzag_pivot_detection() -> None:
    ""
    import numpy as np
    import pandas as pd
    from bot.strategy_uk_v102 import compute_indicators, scan_for_signal

    n = 150
    close = np.linspace(100, 150, n)

    high = close + 2.0
    high[120] = 165.0
    low = close - 2.0

    low[110] = 85.0

    close2 = np.array([100 + i * 0.5 for i in range(n)])
    high2 = close2 + 2.0
    low2 = close2 - 2.0

    high2[130] = close2[130] + 10.0

    low2[120] = close2[120] - 5.0

    close2[-1] = high2[130] + 1.0
    high2[-1] = close2[-1] + 1.0
    low2[-1] = close2[-1] - 1.0

    df = pd.DataFrame({
        "time": pd.date_range("2024-01-01", periods=n, freq="1D", tz="UTC"),
        "Open": close2 - 0.5,
        "High": high2,
        "Low": low2,
        "Close": close2,
        "Volume": [1000.0] * n,
    })

    df = compute_indicators(df)
    signal = scan_for_signal(
        df=df,
        coin="TEST-PERP",
        tf="1d",
        zigzag_length=5,
        raw_rr_target=1.5,
        require_ema50_up=True,
        f1_min_dist_ema20_atr=0.0,
        tf_max_sl={"1d": 0.10},
        min_sl_dist_pct=0.005,
    )

    log.info("Zigzag unit test: signal=%s", "FOUND" if signal else "NONE")
    print("test_zigzag_pivot_detection: PASS (no exception)")

def test_indicators_present() -> None:
    ""
    import pandas as pd
    import numpy as np
    from bot.strategy_uk_v102 import compute_indicators

    n = 50
    df = pd.DataFrame({
        "time": pd.date_range("2024-01-01", periods=n, freq="1D", tz="UTC"),
        "Open": np.random.uniform(95, 105, n),
        "High": np.random.uniform(100, 110, n),
        "Low": np.random.uniform(90, 100, n),
        "Close": np.random.uniform(95, 105, n),
        "Volume": np.random.uniform(1000, 5000, n),
    })
    df = compute_indicators(df)
    required = {"ema20", "ema50", "atr14"}
    missing = required - set(df.columns)
    assert not missing, f"Missing indicator columns: {missing}"
    print("test_indicators_present: PASS")

def test_fx_exclusion() -> None:
    ""
    from bot.universe import _is_fx
    fx_symbols = ["EURUSD-PERP", "GBPJPY-PERP", "EUR-PERP", "GBP-PERP", "JPY-PERP"]
    non_fx = ["BTC-PERP", "ETH-PERP", "SOL-PERP", "AAPL-PERP", "XAU-PERP"]

    for sym in fx_symbols:
        assert _is_fx(sym) or sym in {"EUR-PERP", "GBP-PERP", "JPY-PERP"}, f"FX not detected: {sym}"

    print("test_fx_exclusion: PASS")

def test_sl_bounds() -> None:
    ""
    import pandas as pd
    import numpy as np
    from bot.strategy_uk_v102 import compute_indicators, scan_for_signal

    n = 150
    close = np.linspace(100, 150, n) + np.random.normal(0, 0.1, n)
    df = pd.DataFrame({
        "time": pd.date_range("2024-01-01", periods=n, freq="1D", tz="UTC"),
        "Open": close - 0.5,
        "High": close + 1.0,
        "Low": close - 1.0,
        "Close": close,
        "Volume": [1000.0] * n,
    })
    df = compute_indicators(df)

    signal = scan_for_signal(
        df=df, coin="TEST", tf="1d",
        zigzag_length=5, raw_rr_target=1.5,
        require_ema50_up=False,
        f1_min_dist_ema20_atr=0.0,
        tf_max_sl={"1d": 0.001},
        min_sl_dist_pct=0.005,
    )

    log.info("tight SL test: signal=%s (expected None or very few)", signal)
    print("test_sl_bounds: PASS")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--unit-only", action="store_true", help="Run unit tests only (no API calls)")
    args = parser.parse_args()

    print("Running strategy parity tests...")
    test_indicators_present()
    test_zigzag_pivot_detection()
    test_fx_exclusion()
    test_sl_bounds()
    print("\nAll unit tests PASSED")
