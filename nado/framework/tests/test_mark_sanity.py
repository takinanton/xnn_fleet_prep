""
from bot.exchange_nado import (
    _valid_x18_side, _assert_sane_px, I128_MAX, MARK_SANITY_MAX,
)

try:
    import pytest
    raises = pytest.raises
except ModuleNotFoundError:
    import contextlib

    @contextlib.contextmanager
    def raises(exc):
        try:
            yield
        except exc:
            return
        raise AssertionError(f"DID NOT RAISE {exc.__name__}")

def test_sentinel_and_empty_sides_are_invalid():
    assert _valid_x18_side(str(I128_MAX)) is None
    assert _valid_x18_side(str(I128_MAX + 5)) is None
    assert _valid_x18_side("0") is None
    assert _valid_x18_side("-5") is None
    assert _valid_x18_side(None) is None
    assert _valid_x18_side("abc") is None

def test_real_x18_side_decodes():
    assert abs(_valid_x18_side("572771779999999919") - 0.5727717) < 1e-4
    assert abs(_valid_x18_side("4350400000000000000000") - 4350.4) < 1e-6

def test_guard_rejects_insane_prices():
    for bad in (8.5e19, I128_MAX / 1e18, MARK_SANITY_MAX, 1e7, 0.0, -1.0, float("nan")):
        with raises(ValueError):
            _assert_sane_px("X-PERP", bad, "test")

def test_guard_allows_real_prices():
    for ok in (0.5695, 4350.4, 583.0, 100000.0, 9_999_999.0):
        _assert_sane_px("X-PERP", ok, "test")

if __name__ == "__main__":
    test_sentinel_and_empty_sides_are_invalid()
    test_real_x18_side_decodes()
    test_guard_rejects_insane_prices()
    test_guard_allows_real_prices()
    print("ALL PASS")
