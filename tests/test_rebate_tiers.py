"""Tests for the volume-tier rebate replay (src/intellifi/rebate.py). Run: .venv/bin/python tests/test_rebate_tiers.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import duckdb                         # noqa: E402
from intellifi import rebate          # noqa: E402


def test_tier_rate_boundaries():
    assert rebate.tier_rate(0) == 0.0 and rebate.tier_rate(199_999.99) == 0.0
    assert rebate.tier_rate(200_000) == 0.03 and rebate.tier_rate(999_999) == 0.03
    assert rebate.tier_rate(1_000_000) == 0.07 and rebate.tier_rate(4_000_000) == 0.10
    assert rebate.tier_rate(9_999_999) == 0.10 and rebate.tier_rate(10_000_000) == 0.15 and rebate.tier_rate(1e12) == 0.15


def test_sql_rate_agrees_with_python():
    con = duckdb.connect()
    for v in (0, 199_999.99, 200_000, 500_000, 1e6, 3.9e6, 4e6, 9.99e6, 1e7, 5e9):
        assert con.sql(f"SELECT {rebate.tier_rate_sql(str(float(v)))}").fetchone()[0] == rebate.tier_rate(v)


def test_trailing_window_and_both_rules():
    """One maker with 40,000 of weighted volume a day and 1,000 of fees a day; one tiny maker; one who stops."""
    con = duckdb.connect()
    con.execute("""CREATE TABLE raw AS
        SELECT 'big' wallet, d day_idx, 40000.0 wv_all, 40000.0 wv_feeact, 1000.0 fee_gen, 200.0 pool_known, 0.0 fee_norho FROM range(100, 160) r(d)
        UNION ALL SELECT 'small', d, 100.0, 100.0, 2.5, 0.4, 0.5 FROM range(100, 160) r(d)
        UNION ALL SELECT 'gone', d, 300000.0, 0.0, 10.0, 2.0, 0.0 FROM range(100, 103) r(d)
        UNION ALL SELECT 'gone', 150, 1.0, 1.0, 10.0, 2.0, 0.0""")
    con.execute("""CREATE TABLE md AS SELECT wallet, CAST(day_idx AS INTEGER) day_idx, CAST(wv_all AS DOUBLE) wv_all,
        CAST(wv_feeact AS DOUBLE) wv_feeact, CAST(fee_gen AS DOUBLE) fee_gen, CAST(pool_known AS DOUBLE) pool_known,
        CAST(fee_norho AS DOUBLE) fee_norho FROM raw""")
    rebate.apply_tiers(con, "md", "t", window_days=30, rho_default=0.2)
    big = dict(con.sql("SELECT day_idx, rate FROM t WHERE wallet='big'").fetchall())
    # the trailing window excludes the day itself: 5 completed days = 200,000 -> tier 1 on day 105; 25 days = 1,000,000 on day 125
    assert big[100] == 0.0 and big[104] == 0.0 and big[105] == 0.03 and big[124] == 0.03 and big[125] == 0.07
    assert big[159] == 0.07                                   # a full window holds 30 x 40,000 = 1.2M, never 4M
    v = dict(con.sql("SELECT day_idx, v30 FROM t WHERE wallet='big'").fetchall())
    assert v[100] == 0 and v[130] == 30 * 40000.0 and v[159] == 30 * 40000.0
    incl = dict(con.sql("SELECT day_idx, rate_incl FROM t WHERE wallet='big'").fetchall())
    assert incl[104] == 0.03                                  # including the day itself the fifth day already qualifies
    small = con.sql("SELECT sum(reb_tier), sum(reb_pool), max(rate) FROM t WHERE wallet='small'").fetchone()
    assert small[0] == 0 and small[2] == 0 and abs(small[1] - 60 * (0.4 + 0.2 * 0.5)) < 1e-9
    # 'gone' trades 300,000 a day for three days in fee-free markets: no tier under the rule as stated ...
    assert con.sql("SELECT max(rate), sum(reb_tier) FROM t WHERE wallet='gone'").fetchone() == (0.0, 0.0)
    # ... and tier 1 on days 101-102 if fee-free volume counted, gone again once that volume has left the window
    gone = dict(con.sql("SELECT day_idx, rate_alt FROM t WHERE wallet='gone'").fetchall())
    assert gone[100] == 0.0 and gone[101] == 0.03 and gone[102] == 0.03 and gone[150] == 0.0
    g = con.sql("SELECT sum(reb_tier_alt) FROM t WHERE wallet='gone'").fetchone()[0]
    assert abs(g - 2 * 0.03 * 10.0) < 1e-9
    tot = con.sql("SELECT sum(reb_tier), sum(reb_tier_min) FROM t WHERE wallet='big'").fetchone()
    assert abs(tot[0] - (20 * 0.03 + 35 * 0.07) * 1000.0) < 1e-6 and tot[0] == tot[1]
    # the 1 USD daily minimum removes a payout of 0.90 a day: 30 a day of fees at 3%
    con.execute("""CREATE TABLE md2 AS SELECT 'edge' wallet, CAST(d AS INTEGER) day_idx, CAST(50000 AS DOUBLE) wv_all,
        CAST(50000 AS DOUBLE) wv_feeact, CAST(30 AS DOUBLE) fee_gen, CAST(6 AS DOUBLE) pool_known, CAST(0 AS DOUBLE) fee_norho
        FROM range(100, 110) r(d)""")
    rebate.apply_tiers(con, "md2", "t2", window_days=30, rho_default=0.2)
    e = con.sql("SELECT sum(reb_tier), sum(reb_tier_min), sum(reb_pool) FROM t2").fetchone()
    assert abs(e[0] - 6 * 0.03 * 30) < 1e-9 and e[1] == 0 and e[2] == 60   # tier 1 from day 104 (4 x 50,000 = 200,000)


def test_padding_breakeven():
    b = rebate.padding_breakeven()
    assert [r["floor"] for r in b] == [200_000.0, 1_000_000.0, 4_000_000.0, 10_000_000.0]
    x = [r["max_gap_over_real_volume"] for r in b]
    assert abs(x[0] - 0.03) < 1e-12 and abs(x[1] - 0.04 / 0.97) < 1e-12 and abs(x[3] - 0.05 / 0.90) < 1e-12
    # at the break-even gap the fee paid on the padding equals the extra rebate on the real flow
    r = b[3]; V = 9_000_000.0; gap = r["max_gap_over_real_volume"] * V; phi = 0.05
    cost = phi * gap * (1 - r["rate_below"]); gain = (r["rate_above"] - r["rate_below"]) * phi * V
    assert abs(cost - gain) < 1e-6
    cheap = rebate.padding_breakeven(0.2)
    assert abs(cheap[3]["max_gap_over_real_volume"] - 5 * x[3]) < 1e-12


def test_sports_is_the_only_class_with_its_fee_rate_and_share():
    con = duckdb.connect()
    tags = ["crypto", "sports", "finance", "politics", "tech", "mentions", "geopolitics", "world", "economics", "culture",
            "weather", "other"]
    con.execute("CREATE TABLE c AS SELECT [x] tags FROM (SELECT unnest(?) x)", [tags])
    got = con.sql(f"SELECT tags[1], CAST({rebate._FEERATE} AS DOUBLE), CAST({rebate._RHO} AS DOUBLE) FROM c").fetchall()
    assert [g[0] for g in got if (g[1], g[2]) == rebate.SPORTS_CLASS] == ["sports"]


def test_pool_share_is_dated_for_sports_only():
    import datetime as dt
    d = rebate.SPORTS_SHARE_CHANGE_DAY
    assert dt.date(1970, 1, 1) + dt.timedelta(days=d) == dt.date(2026, 7, 10)
    con = duckdb.connect()
    con.execute("CREATE TABLE x (name VARCHAR, feeRate DECIMAL(12,2), rho DECIMAL(12,2), day_idx INTEGER)")
    con.execute("INSERT INTO x VALUES ('sports_before', 0.05, 0.20, ?), ('sports_on', 0.05, 0.20, ?), ('crypto', 0.07, 0.20, ?),"
                " ('other_before', 0.05, 0.25, ?), ('finance', 0.04, 0.25, ?), ('free', 0.00, 0.00, ?), ('unknown', NULL, NULL, ?)",
                [d - 1, d, d - 1, d - 1, d, d, d])
    got = dict(con.sql(f"SELECT name, CAST({rebate.pool_share_sql('feeRate', 'rho', 'day_idx')} AS DOUBLE) FROM x").fetchall())
    assert got == {"sports_before": 0.25, "sports_on": 0.15, "crypto": 0.20, "other_before": 0.25, "finance": 0.25,
                   "free": 0.0, "unknown": None}


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn(); print("ok  ", fn.__name__)
    print(f"{len(fns)} tests passed")
