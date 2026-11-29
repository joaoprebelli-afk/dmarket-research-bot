import pytest

from dmr.fees import FeeSchedule, net_edge
from dmr.money import MoneyError, bps, cents_from_dollars, cents_from_str, fmt, fraction_of


def test_cents_parsing():
    assert cents_from_str("1599") == 1599
    assert cents_from_dollars("15.99") == 1599
    assert cents_from_dollars("1550.00") == 155000
    assert cents_from_dollars("0.005") == 1  # half-up
    for bad in ("-1", "abc", "1.5", ""):
        with pytest.raises(MoneyError):
            cents_from_str(bad)
    for bad in ("-0.01", "nan", "inf", "x"):
        with pytest.raises(MoneyError):
            cents_from_dollars(bad)
    with pytest.raises(MoneyError):
        cents_from_dollars(15.99)  # floats rejected


def test_fraction_rounds_up_for_fees():
    assert fraction_of(1001, "0.10") == 101
    assert fraction_of(1000, "0.10") == 100
    with pytest.raises(MoneyError):
        fraction_of(100, "1.5")


def test_bps_and_fmt():
    assert bps(5, 1000) == 50
    assert bps(-25, 1000) == -250
    assert fmt(1599) == "$15.99" and fmt(-5) == "-$0.05"


def test_seller_fee_minimum():
    f = FeeSchedule("0.05", 10, "test", True)
    assert f.seller_fee(100) == 10     # min applies
    assert f.seller_fee(1000) == 50


def test_net_edge_round_trip():
    f = FeeSchedule("0.10", 1, "test", False)
    e = net_edge(buy_cents=800, sell_cents=1000, fees=f, slippage_cents=10)
    assert e.seller_fee_cents == 100
    assert e.net_cents == 1000 - 100 - 10 - 800 == 90
    assert e.net_bps == 1125
    assert e.fees_verified is False


def test_net_edge_negative_when_spread_below_fee():
    f = FeeSchedule("0.10", 1, "test", True)
    assert net_edge(950, 1000, f).net_cents == -50
