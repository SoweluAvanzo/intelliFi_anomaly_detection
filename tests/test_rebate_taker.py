"""Taker rebate tiers of the sample period: rate lookup and the trailing-window replay on a toy table."""
import duckdb
import pytest

from intellifi import rebate


def test_rate_lookup_matches_the_schedule():
    assert rebate.taker_tier_rate(0) == 0.0
    assert rebate.taker_tier_rate(1_999.99) == 0.0
    assert rebate.taker_tier_rate(2_000) == 0.03
    assert rebate.taker_tier_rate(199_999) == 0.08
    assert rebate.taker_tier_rate(200_000) == 0.18
    assert rebate.taker_tier_rate(3_999_999) == 0.32
    assert rebate.taker_tier_rate(4_000_000) == 0.44
    assert rebate.taker_tier_rate(1e9) == 0.50


def _toy(con):
    s = rebate.TAKER_PROGRAM_START_DAY
    con.execute("CREATE TABLE td (wallet VARCHAR, day_idx INTEGER, fee DOUBLE, wvw DOUBLE)")
    rows = [("a", s - 40, 10.0, 5_000.0),      # outside every window used below
            ("a", s - 10, 10.0, 1_500.0),
            ("a", s, 100.0, 600.0),            # window before the day: 1,500 -> no tier; with the day: 2,100 -> 3%
            ("a", s + 1, 100.0, 0.0),          # window: 1,500 + 600 = 2,100 -> 3%
            ("a", s + 25, 100.0, 0.0),         # window (s-5 .. s+24): 600 -> no tier
            ("b", s - 1, 50.0, 250_000.0),     # before launch: never rebated itself
            ("b", s + 2, 200.0, 0.0)]          # window: 250,000 -> 18%
    con.executemany("INSERT INTO td VALUES (?, ?, ?, ?)", rows)
    return s


def _reb(con, **kw):
    rebate.apply_taker_tiers(con, **kw)
    return {(w, d): (v, r, x) for w, d, v, r, x in
            con.execute("SELECT wallet, day_idx, v30, rate, rebate FROM tt").fetchall()}


def test_window_excludes_the_day_and_starts_at_launch():
    con = duckdb.connect(); s = _toy(con); t = _reb(con)
    assert t[("a", s)] == (1_500.0, 0.0, 0.0)
    assert t[("a", s + 1)] == pytest.approx((2_100.0, 0.03, 3.0))
    assert t[("a", s + 25)] == (600.0, 0.0, 0.0)
    assert t[("b", s - 1)][2] == 0.0
    assert t[("b", s + 2)] == pytest.approx((250_000.0, 0.18, 36.0))


def test_window_including_the_day():
    con = duckdb.connect(); s = _toy(con); t = _reb(con, include_today=True)
    assert t[("a", s)] == pytest.approx((2_100.0, 0.03, 3.0))


def test_history_before_launch_can_be_dropped():
    con = duckdb.connect(); s = _toy(con); t = _reb(con, history_from=s)
    assert t[("a", s + 1)] == (600.0, 0.0, 0.0)
    assert t[("b", s + 2)] == (0.0, 0.0, 0.0)
