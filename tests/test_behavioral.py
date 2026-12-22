"""Behavioural tests: estimators against textbook formulas, the classification rule on boundary cases, the two
extractions on hand-made fills, and the position replay, decision panel, event table and round bets against
slow reference implementations written from their definitions, on a small synthetic record."""
import json
import math

import duckdb
import numpy as np
import pandas as pd
import pytest

from intellifi.behavioral import (
    AMOUNT_DECIMALS,
    PRICE_DECIMALS,
    classify,
    events,
    panel,
    pipeline,
    positions,
    records,
    rounds,
    signals,
)
from intellifi.behavioral import estimators as est

DAY = 86400


def _write(df, path):
    con = duckdb.connect()
    con.register("df", df)
    con.execute(f"COPY df TO '{path}' (FORMAT PARQUET)")
    con.close()


def _read(path):
    return duckdb.connect().sql(f"SELECT * FROM '{path}'").df()


# ------------------------------------------------------------------------------------------------- estimators
def _sandwich(Xr, e, cl):
    """Cluster-robust covariance of OLS from residualised regressors, with the factor G/(G-1)."""
    bread = np.linalg.inv(Xr.T @ Xr)
    meat = np.zeros((Xr.shape[1],) * 2)
    for g in np.unique(cl):
        s = Xr[cl == g].T @ e[cl == g]
        meat += np.outer(s, s)
    G = len(np.unique(cl))
    return bread @ meat @ bread * G / (G - 1)


def _partial_out(v, dummies):
    return v - dummies @ np.linalg.lstsq(dummies, v, rcond=None)[0]


def _toy(n=600, seed=0):
    rng = np.random.default_rng(seed)
    g = rng.integers(0, 40, n)
    c1 = rng.integers(0, 25, n)
    c2 = rng.integers(0, 12, n)
    X = rng.normal(size=(n, 2)) + (g % 5)[:, None] * 0.3
    y = 0.7 * X[:, 0] - 0.2 * X[:, 1] + rng.normal(size=n) * (1 + (c1 % 3)) + g * 0.1
    return y, X, g, c1, c2


def test_fe_ols_equals_dummy_variable_regression():
    y, X, g, c1, _ = _toy()
    r = est.fe_ols(y, X, fe=g, cl=c1, names=["a", "b"])
    D = (g[:, None] == np.unique(g)[None, :]).astype(float)
    full = np.linalg.lstsq(np.column_stack([X, D]), y, rcond=None)[0]
    assert [r["coef"]["a"], r["coef"]["b"]] == pytest.approx(full[:2], abs=1e-10)
    Xr, yr = _partial_out(X, D), _partial_out(y, D)
    V = _sandwich(Xr, yr - Xr @ full[:2], c1)
    assert [r["se"]["a"], r["se"]["b"]] == pytest.approx(np.sqrt(np.diag(V)), rel=1e-9)
    assert r["n"] == len(y) and r["cells"] == len(np.unique(g)) and r["clusters"] == 25


def test_fe_ols_drops_cells_of_one_and_incomplete_rows():
    y, X, g, c1, _ = _toy()
    g = g.copy()
    g[0] = 999                                        # a cell with a single observation
    y = y.copy()
    y[1] = np.nan
    r = est.fe_ols(y, X, fe=g, cl=c1)
    keep = np.ones(len(y), bool)
    keep[[0, 1]] = False
    for v in np.unique(g[keep]):                      # dropping the two rows may leave new single cells
        if (g[keep] == v).sum() == 1:
            keep &= g != v
    r2 = est.fe_ols(y[keep], X[keep], fe=g[keep], cl=c1[keep])
    assert r["n"] == keep.sum() == r2["n"]
    assert r["coef"] == pytest.approx(r2["coef"])


def test_two_way_clustering_is_sum_minus_intersection():
    y, X, g, c1, c2 = _toy()
    r = est.fe_ols(y, X, fe=g, cl=c1, cl2=c2)
    D = (g[:, None] == np.unique(g)[None, :]).astype(float)
    Xr, yr = _partial_out(X, D), _partial_out(y, D)
    e = yr - Xr @ np.linalg.lstsq(Xr, yr, rcond=None)[0]
    V = _sandwich(Xr, e, c1) + _sandwich(Xr, e, c2) - _sandwich(Xr, e, c1 * 1000 + c2)
    assert list(r["se"].values()) == pytest.approx(np.sqrt(np.diag(V)), rel=1e-9)


def test_ols_lean_matches_fe_ols_without_a_fixed_effect():
    y, X, _, c1, c2 = _toy()
    a = est.fe_ols(y, X, cl=c1, cl2=c2)
    b = est.ols_lean(y, X.copy(), c1, c2)
    assert list(b["coef"].values()) == pytest.approx(list(a["coef"].values()), abs=1e-10)
    assert list(b["se"].values()) == pytest.approx(list(a["se"].values()), rel=1e-9)
    one = est.ols_lean(y, X.copy(), c1)
    assert list(one["se"].values()) == pytest.approx(list(est.fe_ols(y, X, cl=c1)["se"].values()),
                                                     rel=1e-9)
    # when every (cl, cl2) pair occurs once, the shortcut for the intersection term gives the same numbers
    u1, u2 = np.arange(len(y)) % 30, np.arange(len(y)) // 30
    full = est.ols_lean(y, X.copy(), u1, u2)
    fast = est.ols_lean(y, X.copy(), u1, u2, pair_unique=True)
    assert list(fast["se"].values()) == pytest.approx(list(full["se"].values()), rel=1e-9)


def test_twfe_equals_regression_on_two_sets_of_dummies():
    y, X, g, c1, _ = _toy(n=900, seed=3)
    g2 = np.random.default_rng(5).integers(0, 30, len(y))
    r = est.twfe(y, X, g, g2, c1, ["a", "b"], tol=1e-11)
    D = np.column_stack([(g[:, None] == np.unique(g)[None, :]),
                         (g2[:, None] == np.unique(g2)[None, :])]).astype(float)
    full = np.linalg.lstsq(np.column_stack([X, D]), y, rcond=None)[0]
    assert [r["coef"]["a"], r["coef"]["b"]] == pytest.approx(full[:2], abs=1e-8)
    Xr, yr = _partial_out(X, D), _partial_out(y, D)
    V = _sandwich(Xr, yr - Xr @ full[:2], c1)
    assert [r["se"]["a"], r["se"]["b"]] == pytest.approx(np.sqrt(np.diag(V)), rel=1e-6)
    assert r["n"] == len(y)


def test_twfe_drops_singletons_until_none_is_left():
    y, X, g, c1, _ = _toy(n=300, seed=4)
    g, g2 = g.copy(), np.arange(len(y)) % 20
    g[0], g2[1] = 777, 888
    r = est.twfe(y, X, g, g2, c1, ["a", "b"])
    keep = np.ones(len(y), bool)
    while True:                                       # prune by hand until no cell of one is left
        lone = [i for i in np.flatnonzero(keep)
                if (g[keep] == g[i]).sum() == 1 or (g2[keep] == g2[i]).sum() == 1]
        if not lone:
            break
        keep[lone] = False
    assert not keep[0] and not keep[1]
    assert r["n"] == keep.sum() and r["accounts_fe"] == len(np.unique(g[keep]))
    assert r["cells_fe"] == len(np.unique(g2[keep]))


def test_boot_ratio_diff_point_estimate_and_seed():
    df = pd.DataFrame({"w": [1, 1, 2, 2, 3, 3, 4, 4], "rg": [1, 0, 1, 1, 0, 0, 1, 0],
                       "pg": [1, 1, 1, 1, 1, 1, 1, 1], "rl": [0, 0, 1, 0, 0, 0, 0, 0],
                       "pl": [1, 1, 1, 1, 1, 0, 1, 1]})
    a = est.boot_ratio_diff(df, "w", "rg", "pg", "rl", "pl")
    assert a[0] == pytest.approx(4 / 8 - 1 / 7) and a[3:] == (pytest.approx(0.5), pytest.approx(1 / 7), 4)
    assert a == est.boot_ratio_diff(df, "w", "rg", "pg", "rl", "pl")
    assert a[1] <= a[0] <= a[2]


# --------------------------------------------------------------------------------------------- classification
def _sig(**kw):
    base = {"n_tk": 0, "tk_days": 0, "quiet6": 0.0, "fastx": 0.0, "tk_day_p90": 0.0, "mk_mdays": 0,
            "mk_two_mdays": 0, "mk_breadth_p90": 0.0}
    return {**base, **kw}


def test_classification_rule_at_its_thresholds():
    rows = {
        "round the clock": _sig(n_tk=100, tk_days=10, quiet6=0.10),
        "almost round the clock": _sig(n_tk=100, tk_days=10, quiet6=0.099),
        "fast": _sig(n_tk=50, tk_days=1, fastx=0.05),
        "fast but few orders": _sig(n_tk=49, tk_days=9, fastx=0.50),
        "volume": _sig(n_tk=400, tk_days=2, tk_day_p90=200),
        "quoting": _sig(mk_two_mdays=30, mk_mdays=60, mk_breadth_p90=5),
        "one-sided resting": _sig(n_tk=30, tk_days=6, mk_two_mdays=30, mk_mdays=61,
                                  mk_breadth_p90=5),
        "by hand": _sig(n_tk=20, tk_days=5, quiet6=0.02, fastx=0.01, tk_day_p90=50),
        "by hand, some two-sided fills": _sig(n_tk=20, tk_days=5, mk_two_mdays=9, mk_mdays=9),
        "busy day": _sig(n_tk=60, tk_days=6, tk_day_p90=51),
        "few orders": _sig(n_tk=19, tk_days=19),
        "few days": _sig(n_tk=40, tk_days=4),
    }
    s = pd.DataFrame(rows).T
    s.loc["never took"] = np.nan
    out = classify.classify(s)
    assert out.cls.to_dict() == {
        "round the clock": "automated", "almost round the clock": "unclassified", "fast": "automated",
        "fast but few orders": "unclassified", "volume": "automated", "quoting": "automated",
        "one-sided resting": "unclassified", "by hand": "human",
        "by hand, some two-sided fills": "human", "busy day": "unclassified",
        "few orders": "occasional", "few days": "occasional", "never took": "occasional"}
    assert out.loc["round the clock", list(classify.RULES)].tolist() == [True, False, False, False]
    assert out.loc["quoting", list(classify.RULES)].tolist() == [False, False, False, True]


def test_account_table_ids_are_unique_across_groups(tmp_path):
    s = pd.DataFrame([{"wallet": w, **_sig(n_tk=30, tk_days=6)} for w in ("0xb", "0xa", "0xc")])
    _write(s, tmp_path / "sig.parquet")
    classify.account_table(tmp_path / "sig.parquet", tmp_path / "acct.parquet", 7)
    a = _read(tmp_path / "acct.parquet")
    assert a.wallet.tolist() == ["0xa", "0xb", "0xc"]
    assert a.wid.tolist() == [70_000_000, 70_000_001, 70_000_002] and a.main.all()


# --------------------------------------------------------------------------------------------------- signals
def _trades(rows):
    return pd.DataFrame(rows, columns=["wallet", "cid", "ts", "rl", "sgn", "sh", "pe", "n_fills"])


def test_signals_on_hand_made_orders(tmp_path):
    h = 3600
    rows = [
        # account a: three own orders within two seconds, the second in another market
        ("a", "m1", 0, "T", 1, 10.0, 0.5, 2), ("a", "m2", 1, "T", 1, 7.0, 0.33, 1),
        ("a", "m2", 2, "T", -1, 4.0, 0.25, 1),
        # the same second in the same market on both sides is one order
        ("a", "m2", 2, "T", 1, 4.0, 0.75, 1),
        # resting fills: both sides of m1 on day 0, one side of m3 on day 0, one side of m1 on day 1
        ("a", "m1", 50, "M", 1, 5.0, 0.4, 1), ("a", "m1", 60, "M", -1, 5.0, 0.6, 1),
        ("a", "m3", 70, "M", 1, 5.0, 0.4, 1), ("a", "m1", DAY + 5, "M", 1, 5.0, 0.4, 3),
    ]
    # account b: one own order in every hour of the day, and one more at hour 0
    rows += [("b", "m1", k * h + 10, "T", 1, 2.0, 0.5, 1) for k in range(24)]
    rows += [("b", "m1", 20, "T", 1, 2.0, 0.5, 1)]
    # account c: one dollar, as 1.1 shares at a price one unit in the last place below 1/1.1
    below = float(np.nextafter(1 / 1.1, 0))
    assert 1.1 * below < 1
    rows += [("c", "m1", 30, "T", 1, 1.1, below, 1)]
    _write(_trades(rows), tmp_path / "f.parquet")
    signals.account_signals(tmp_path / "f.parquet", tmp_path / "sig.parquet")
    s = _read(tmp_path / "sig.parquet").set_index("wallet")
    a, b = s.loc["a"], s.loc["b"]
    assert s.loc["c"].n_round_base == 1 and s.loc["c"].round_usd == 1.0
    assert (a.n_rows, a.fills, a.n_mk_rows, a.n_mkts, a.days_any) == (8, 11, 4, 3, 2)
    assert (a.n_tk, a.tk_days) == (3, 1)
    assert a.fastx == pytest.approx(0.5) and a.fast2 == pytest.approx(1.0)
    # sized orders: 10 x 0.5 = 5 dollars (whole), 7 x 0.33 = 2.31 (not); the third is 8 shares at 0.5
    assert a.n_round_base == 3 and a.round_usd == pytest.approx(2 / 3)
    assert a.multi == 0 and a.quiet6 == 0 and pd.isna(a.quiet_h0)
    assert (a.tk_day_max, a.tk_day_mean) == (3, 3)
    assert (a.mk_mdays, a.mk_two_mdays, a.mk_breadth_max, a.mk_days) == (3, 1, 2, 2)
    assert b.n_tk == 25 and b.quiet6 == pytest.approx(6 / 25) and b.fastx == 0
    # even weeks only: every row above lies in week 0
    signals.account_signals(tmp_path / "f.parquet", tmp_path / "odd.parquet", where=signals.ODD_WEEKS)
    assert len(_read(tmp_path / "odd.parquet")) == 0


def test_anchors_on_hand_made_orders(tmp_path):
    rows = [("a", f"m{j}", 100, "T", 1, 1.0, 0.5, 1) for j in range(3)]          # 3 markets in a second
    rows += [("a", "m0", 100, "T", -1, 1.0, 0.5, 1)]                             # same order, other side
    rows += [("a", f"m{j}", 130, "T", 1, 1.0, 0.5, 1) for j in range(2)]         # 2 markets in a second
    rows += [("a", "m0", k * 3600 + 5, "T", 1, 1.0, 0.5, 1) for k in (2, 3, 4, 6)]   # hours 0,2,3,4,6
    rows += [("a", "m9", 100, "M", 1, 1.0, 0.5, 1)]                              # resting fills ignored
    rows += [("b", "m0", 7, "M", 1, 1.0, 0.5, 1)]                                # never took: absent
    _write(_trades(rows), tmp_path / "f.parquet")
    signals.anchors(tmp_path / "f.parquet", tmp_path / "x.parquet")
    x = _read(tmp_path / "x.parquet").set_index("wallet")
    assert list(x.index) == ["a"]
    assert x.loc["a", ["sec3", "sec2", "sec_max", "run_h", "day_max", "min_max"]].tolist() == \
        [1, 2, 3, 3, 9, 3]


# ----------------------------------------------------------------------------------------------- extraction
def test_consolidate_merges_rows_split_over_pieces(tmp_path):
    d = tmp_path / "k=0"
    d.mkdir()
    _write(_trades([("a", "m", 5, "T", 1, 10.0, 0.40, 2), ("a", "m", 9, "M", -1, 1.0, 0.5, 1)]),
           d / "c0.parquet")
    _write(_trades([("a", "m", 5, "T", 1, 30.0, 0.60, 3)]), d / "c1.parquet")
    n, wallets, fills = records.consolidate(d, tmp_path / "f.parquet")
    f = _read(tmp_path / "f.parquet")
    assert (n, wallets, fills) == (2, 1, 6)
    r = f[f.ts == 5].iloc[0]
    assert (r.sh, r.n_fills) == (40.0, 5) and r.pe == pytest.approx(0.55)


def _archive_day(path, rows):
    cols = ["taker", "maker", "condition_id", "block_timestamp", "price", "usdc_amount", "p_event",
            "taker_direction", "D", "market_slug", "category", "category_refined", "outcome_seq",
            "outcome_label", "winning_outcome_label", "resolution_status", "taker_base_fee",
            "neg_risk"]
    df = pd.DataFrame(rows, columns=cols[:9])
    df["market_slug"] = "will-it-" + df.condition_id
    df["category"], df["category_refined"] = "Other", "Other"
    df["outcome_seq"] = np.where(df.D * np.where(df.taker_direction == "BUY", 1, -1) > 0, 1, 2)
    df["outcome_label"] = np.where(df.outcome_seq == 1, "Yes", "No")
    df["winning_outcome_label"], df["resolution_status"] = "Yes", "resolved"
    df["taker_base_fee"] = np.where(df.condition_id == "c2", 100, 0)
    df["neg_risk"] = False
    for c in ("resolved_at", "close_at", "opens_at"):
        df[c] = pd.Timestamp("2026-03-01", tz="UTC")
    _write(df[[*cols, "resolved_at", "close_at", "opens_at"]], path)


def test_first_record_extraction_signs_and_filters(tmp_path):
    arc = tmp_path / "arc" / "daily_aligned"
    arc.mkdir(parents=True)
    _archive_day(arc / "2026_03_01.parquet", [
        # taker buys 20 shares of the first outcome at 0.40 from two resting orders in the same second
        ("0xT", "0xM1", "c1", 1000, 0.40, 4.0, 0.40, "BUY", 1),
        ("0xT", "0xM2", "c1", 1000, 0.40, 4.0, 0.40, "BUY", 1),
        # taker buys 10 shares of the second outcome at 0.70: exposure to the first outcome falls, at 0.30
        ("0xT", "0xM1", "c1", 2000, 0.70, 7.0, 0.30, "BUY", -1),
        # not usable: self-trade, price outside (0, 1), no amount
        ("0xT", "0xT", "c1", 3000, 0.50, 5.0, 0.50, "BUY", 1),
        ("0xT", "0xM1", "c1", 3001, 1.00, 5.0, 0.50, "BUY", 1),
        ("0xT", "0xM1", "c1", 3002, 0.50, 0.0, 0.50, "SELL", -1)])
    edge = 0.15 - 0.1                                                # 0.05 short of its last digit
    assert edge < 0.05
    _archive_day(arc / "2026_03_02.parquet", [                       # two fills in the last second
        ("0xM1", "0xT", "c2", DAY + 10, 0.25, 5.0, 0.25, "SELL", -1),
        ("0xM2", "0xT", "c2", DAY + 10, 0.35, 7.0, 0.35, "SELL", -1),
        ("0xT", "0xM1", "c3", DAY + 20, 0.40, 4.0, 0.40, "BUY", 1),
        ("0xT", "0xM1", "c3", DAY + 30, edge, 0.5, edge, "BUY", 1),
        ("0xT", "0xM1", "c3", DAY + 40, 0.04, 0.4, 0.04, "BUY", 1)])
    out = tmp_path / "rec"
    res = records.v1_trades(tmp_path / "arc", out)
    assert res["fill_sides"] == 16 and (out / "_done" / "0000").exists()
    f = duckdb.connect().sql(f"SELECT * EXCLUDE(k) FROM read_parquet('{out}/f/*/*.parquet')").df()
    got = {(r.wallet, r.cid, r.ts, r.rl): (r.sgn, round(r.sh, 9), round(r.pe, 9), r.n_fills)
           for r in f.itertuples() if r.cid != "c3"}
    assert got == {
        ("0xt", "c1", 1000, "T"): (1, 20.0, 0.4, 2),
        ("0xm1", "c1", 1000, "M"): (-1, 10.0, 0.4, 1), ("0xm2", "c1", 1000, "M"): (-1, 10.0, 0.4, 1),
        ("0xt", "c1", 2000, "T"): (-1, 10.0, 0.3, 1), ("0xm1", "c1", 2000, "M"): (1, 10.0, 0.3, 1),
        ("0xm1", "c2", DAY + 10, "T"): (-1, 20.0, 0.25, 1),
        ("0xm2", "c2", DAY + 10, "T"): (-1, 20.0, 0.35, 1),
        ("0xt", "c2", DAY + 10, "M"): (1, 40.0, 0.3, 2)}
    # a second run finds every chunk done and reports the same totals
    assert records.v1_trades(tmp_path / "arc", out)["fill_sides"] == 16
    records.v1_market_tables(tmp_path / "arc", out)
    mk = _read(out / "mk.parquet").set_index("cid")
    assert mk.loc["c1", ["n_fills", "t_first", "t_last", "t_unc"]].tolist() == [4, 1000, 3000, 3000]
    assert mk.loc["c3", ["t_last", "t_unc"]].tolist() == [DAY + 40, DAY + 30]
    assert mk.loc["c1", "p_last"] == 0.5 and mk.loc["c1", "lab1"] == "Yes"
    # the last price of a day is the median over the fills of the last second
    px = _read(out / "px.parquet")
    assert px[["cid", "d"]].values.tolist() == [["c1", 0], ["c2", 1], ["c3", 1]]
    assert px.p.tolist() == pytest.approx([0.5, 0.30, 0.04])
    assert mk.loc["c2", "p_last"] == pytest.approx(0.30)
    assert list(mk.columns[-4:]) == ["p_last", "seq_min", "seq_max", "neg_risk"]
    fee = out / "fee_mk.parquet"
    assert records.v1_fee_markets(tmp_path / "arc", fee)["fee_markets"] == 1
    assert _read(fee).set_index("cid").n_fee.to_dict() == {"c1": 0, "c2": 2, "c3": 0}
    assert records.data_end(out / "mk.parquet") == DAY + 40


def test_second_record_extraction_signs_duplicates_and_filters(tmp_path):
    tape = tmp_path / "tape"
    cols = ["exchange", "block_number", "ts_utc", "tx_hash", "evt_index", "event", "maker", "taker",
            "side", "token_id", "usdc", "shares", "price", "is_taker_order"]
    t0 = pd.Timestamp("2026-05-01", tz="UTC")

    def row(blk, evt, maker, taker, side, tok, shares, price, ex="v2_a", event="OrderFilled",
            taker_order=False, sec=0):
        return (ex, blk, t0 + pd.Timedelta(seconds=sec), f"tx{blk}", evt, event, maker, taker, side,
                tok, shares * price, shares, price, taker_order)

    first = [
        row(100, 1, "0xMA", "0xTA", "BUY", "A0", 10, 0.40),           # maker buys the first outcome
        row(100, 2, "0xMB", "0xTA", "SELL", "A1", 5, 0.60),           # maker sells the second: +1 at 0.40
        row(100, 9, "0xTA", "0xEX", "SELL", "A0", 15, 0.40, taker_order=True),   # the taker's summary
        row(101, 1, "0xMA", "0xTA", "BUY", "A1", 4, 0.30, sec=5),     # maker buys the second: -1 at 0.70
        row(101, 2, "0xMA", "0xMA", "BUY", "A0", 4, 0.30),            # self-trade
        row(101, 3, "0xMA", "0xTA", "BUY", "N0", 4, 0.30),            # market of a multi-outcome group
        row(101, 4, "0xMA", "0xTA", "BUY", "X0", 4, 0.30),            # market of the first record
        row(101, 5, "0xMA", "0xTA", "BUY", "A0", 4, 0.30, ex="other"),          # another contract
        row(101, 6, "0xMA", "0xTA", "BUY", "A0", 4, 0.30, event="OrdersMatched")]
    second = [first[0],                                               # the same log entry, stored again
              row(100_150, 1, "0xMA", "0xTB", "SELL", "A0", 8, 0.90, sec=DAY)]
    for name, rows in (("blocks=100-199", first), ("blocks=100-100199", second)):
        (tape / name).mkdir(parents=True)
        _write(pd.DataFrame(rows, columns=cols), tape / name / "part.parquet")
    cond = pd.DataFrame({
        "condition_id": ["cA", "cN", "cX"], "neg_risk": [False, True, False],
        "outcome_slot_count": [2, 2, 2], "token0": ["A0", "N0", "X0"], "token1": ["A1", "N1", "X1"],
        "winning_outcome_index": pd.array([1, None, 0], dtype="Int32"),
        "resolved_ts_utc": [t0 + pd.Timedelta(days=3), pd.NaT, pd.NaT]})
    _write(cond, tmp_path / "cond.parquet")
    _write(pd.DataFrame({"cid": ["cX"]}), tmp_path / "v1mk.parquet")
    toks = pd.DataFrame({"condition_id": ["cA", "cA"], "market_slug": ["btc-updown-5m-1"] * 2,
                         "tags": [["Up or Down", "Crypto"]] * 2})
    _write(toks, tmp_path / "toks.parquet")
    out = tmp_path / "rec"
    res = records.v2_trades(tape, tmp_path / "cond.parquet", out, exclude_mk=tmp_path / "v1mk.parquet")
    assert res == {"fills": 4, "windows": 2, "windows_done": 2}
    f = duckdb.connect().sql(f"SELECT * EXCLUDE(k) FROM read_parquet('{out}/f/*/*.parquet')").df()
    ts0 = int(t0.timestamp())
    got = {(r.wallet, r.ts - ts0, r.rl, r.sgn): (round(r.sh, 9), round(r.pe, 9), r.n_fills)
           for r in f.itertuples()}
    assert got == {
        ("0xma", 0, "M", 1): (10.0, 0.4, 1), ("0xmb", 0, "M", 1): (5.0, 0.4, 1),
        ("0xta", 0, "T", -1): (15.0, 0.4, 2),
        ("0xma", 5, "M", -1): (4.0, 0.7, 1), ("0xta", 5, "T", 1): (4.0, 0.7, 1),
        ("0xma", DAY, "M", -1): (8.0, 0.9, 1), ("0xtb", DAY, "T", 1): (8.0, 0.9, 1)}
    assert set(f.cid) == {"cA"}
    records.v2_market_tables(out, tmp_path / "cond.parquet", tmp_path / "toks.parquet", tape_dir=tape)
    mk = _read(out / "mk.parquet").iloc[0]
    assert (mk.cid, mk.n_fills, mk.win_lab, mk.status, mk.category) == \
        ("cA", 4, "B", "resolved", "Price Action")
    assert (mk.t_first - ts0, mk.t_last - ts0, mk.t_unc - ts0, mk.p_last) == (0, DAY, DAY, 0.9)
    px = _read(out / "px.parquet")
    assert px.p.tolist() == [0.7, 0.9]                # last price of each day, by block and log index


def test_category_of_a_market_follows_the_first_matching_tag_group():
    con = duckdb.connect()
    q = f"SELECT {records.v2_category_sql()} FROM (SELECT ?::VARCHAR[] tags)"
    assert con.execute(q, [["Crypto", "Up or Down"]]).fetchone()[0] == "Price Action"
    assert con.execute(q, [["Bitcoin", "Finance"]]).fetchone()[0] == "Crypto"
    assert con.execute(q, [["Weather"]]).fetchone()[0] == "Other"
    assert con.execute(q, [None]).fetchone()[0] == "Other"


# ---------------------------------------------------------------------------------------------------- rounds
def test_streak_before_each_round():
    nan = math.nan
    s = rounds.streaks([0, 300, 600, 900, 1500, 1800], [1, 1, 0, nan, 1, 1], 300)
    assert s.tolist()[1:4] == [1.0, 2.0, -1.0] and np.isnan(s[[0, 4]]).all() and s[5] == 1.0
    # an unknown result or a missing round restarts the count
    s = rounds.streaks([0, 300, 600, 900], [1, nan, 1, 1], 300)
    assert np.isnan(s[[0, 2]]).all() and s[1] == 1.0 and s[3] == 1.0
    s = rounds.streaks([0, 600, 900, 1200, 1500], [0, 0, 0, 0, 1], 300)
    assert np.isnan(s[[0, 1]]).all() and s[2:].tolist() == [-1.0, -2.0, -3.0]


# ------------------------------------------------------------------------------- a small synthetic record
D0 = 20_600                                    # first day of the synthetic record, days since 1970
CATS = ["Sports", "Crypto", "Politics", "Other"]
R0 = (D0 + 70) * DAY + 10 * 3600               # start of the sequence of 5-minute rounds, 10:00 UTC
NIGHT = (22, 6)                                # hours in which half of the accounts never trade


def _synthetic_record(d, seed=11):
    """Trades of 26 accounts in 45 ordinary markets and 90 five-minute rounds, with the market tables."""
    rng = np.random.default_rng(seed)
    wallets = [f"0x{i:040x}" for i in range(1, 15)]
    tr, mk = [], []

    def who(t):                                # the first seven accounts keep a quiet night
        night = not NIGHT[1] <= (t % DAY) // 3600 < NIGHT[0]
        return wallets[int(rng.integers(7, 14) if night else rng.integers(14))]

    for i in range(45):
        cid = f"0xm{i:03d}"
        start = D0 * DAY + int(rng.integers(0, 55 * DAY))
        life = int(rng.integers(3 * 3600, 30 * DAY))
        n = int(rng.integers(25, 140))
        ts = np.sort(rng.choice(np.arange(start, start + life), size=n, replace=False))
        win = [1, 0, None][int(rng.choice(3, p=[0.45, 0.45, 0.10]))]
        p = np.clip(0.5 + np.cumsum(rng.normal(0, 0.05, n)), 0.03, 0.97)
        if win is not None:                    # the price settles on the outcome over the last trades
            k = max(3, n // 6)
            p[-k:] = np.linspace(p[-k], 0.99 if win else 0.01, k)
        for t, pe in zip(ts, p, strict=True):
            tr.append((who(int(t)), cid, int(t), "TM"[int(rng.integers(2))],
                       int(rng.choice([1, -1])), float(rng.choice([5, 10, 10, 20, 0.3, 37.5])),
                       float(round(pe, 4)), int(rng.integers(1, 4))))
        mk.append((cid, f"will-it-happen-{i}" if i % 9 else None, CATS[i % 4], "Yes", "No",
                   None if win is None else ("Yes" if win else "No"),
                   "open" if win is None else "resolved"))
    for i in range(12):                        # accounts that place a single bet and never return
        first = min(t for _, c, t, *_ in tr if c == f"0xm{i:03d}")
        tr.append((f"0x{100 + i:040x}", f"0xm{i:03d}", first + 1, "T", 1, 10.0, 0.5, 1))
    for j in range(90):
        if j == 40:
            continue                           # a missing round
        t0 = R0 + 300 * j
        cid = f"0xr{j:03d}"
        up = None if j in (10, 55) else int(rng.integers(2))
        for w in rng.choice(len(wallets), size=6, replace=False):
            for _ in range(int(rng.integers(1, 3))):
                tr.append((wallets[int(w)], cid, int(t0 + rng.integers(-120, 340)),
                           "TM"[int(rng.random() < 0.25)], int(rng.choice([1, -1])),
                           float(rng.choice([5, 10, 20])), float(round(rng.uniform(0.3, 0.7), 3)), 1))
        mk.append((cid, f"btc-updown-5m-{t0}", "Price Action", "Up", "Down",
                   None if up is None else ("Up" if up else "Down"),
                   "open" if up is None else "resolved"))
    f = _trades(tr).drop_duplicates(["wallet", "cid", "ts", "rl", "sgn"])
    f = f.sort_values(["wallet", "cid", "ts", "rl", "sgn"]).reset_index(drop=True)
    m = pd.DataFrame(mk, columns=["cid", "slug", "cat2", "lab1", "lab2", "win_lab", "status"])
    g = f.sort_values("ts").groupby("cid")
    m = m.merge(g.ts.agg(t_first="min", t_last="max").reset_index(), on="cid")
    unc = f[f.pe.between(0.05, 0.95)].groupby("cid").ts.max().rename("t_unc").reset_index()
    m = m.merge(unc, on="cid", how="left").merge(
        g.pe.last().rename("p_last").reset_index(), on="cid")
    m["category"] = m.cat2
    m["t_unc"] = m.t_unc.astype("Int64")
    px = f.assign(d=f.ts // DAY).sort_values("ts").groupby(["cid", "d"]).pe.last()
    px = px.rename("p").reset_index().astype({"d": "int32"})
    d.mkdir(parents=True, exist_ok=True)
    _write(f, d / "f.parquet")
    _write(m, d / "mk.parquet")
    _write(px, d / "px.parquet")
    return f, m, px


@pytest.fixture(scope="module")
def rec(tmp_path_factory):
    """The synthetic record with every per-group output built by the library."""
    d = tmp_path_factory.mktemp("record")
    c = d / "c00"
    f, m, px = _synthetic_record(c)
    for name in ("mk", "px"):
        (c / f"{name}.parquet").rename(d / f"{name}.parquet")
    rounds.market_ids(d / "mk.parquet", d / "mkid.parquet")
    rounds.rounds_table(d / "mk.parquet", d / "rounds.parquet")
    chk = positions.replay(c / "f.parquet", c)
    signals.account_signals(c / "f.parquet", c / "sig.parquet")
    signals.anchors(c / "f.parquet", c / "anchors.parquet")
    classify.account_table(c / "sig.parquet", c / "acct.parquet", 0)
    panel.build(c, d, c / "acct.parquet")
    t_end = records.data_end(d / "mk.parquet")
    events.build(c, d, c / "acct.parquet", c / "ev.parquet", d / "mkid.parquet", t_end=t_end)
    events.add_past(c / "ev.parquet", d / "mk.parquet", d / "mkid.parquet", c / "ev2.parquet")
    rounds.bets(c, d / "rounds.parquet", c / "acct.parquet", c / "bets.parquet")
    (c / "DONE").touch()
    payoff = {r.cid: (None if pd.isna(r.win_lab) else float(r.win_lab == r.lab1))
              for r in m.itertuples()}
    return {"dir": d, "c": c, "f": f, "mk": m.set_index("cid"), "px": px, "check": chk,
            "t_end": t_end, "payoff": payoff, "acct": _read(c / "acct.parquet"),
            "rows": _read(c / "rows.parquet"), "mkid": _read(d / "mkid.parquet")}


def _sign(x):
    return (x > 0) - (x < 0)


def _reference_replay(f, eps=positions.EPS):
    """Labelled trades of every (account, market), by a plain loop over its trades in time order."""
    out = []
    for (w, c), g in f.groupby(["wallet", "cid"], sort=True):
        raw, ep, buys, side, t_open = 0.0, 0, [], 0, None
        for k, r in enumerate(g.sort_values(["ts", "rl", "sgn"]).itertuples(), 1):
            dq = r.sgn * r.sh
            q0 = 0.0 if abs(round(raw, AMOUNT_DECIMALS)) < eps else raw
            raw += dq
            q1 = 0.0 if abs(round(raw, AMOUNT_DECIMALS)) < eps else raw
            if q0 == 0 and q1 == 0:
                continue                                   # too small to open a position
            if q0 == 0:
                parts = [("O", abs(dq), q0, q1, r.n_fills)]
            elif _sign(dq) == _sign(q0):
                parts = [("A", abs(dq), q0, q1, r.n_fills)]
            elif q1 == 0 or _sign(q1) == _sign(q0):
                parts = [("R", abs(dq), q0, q1, r.n_fills)]
            else:                                          # through flat: close, then open the rest
                parts = [("R", abs(q0), q0, 0.0, r.n_fills), ("O", abs(q1), 0.0, q1, 0)]
            for part, (typ, qty, a, b, nf) in enumerate(parts):
                if typ == "O":
                    ep, buys, side, t_open = ep + 1, [], _sign(b), r.ts
                cost0 = (sum(x * y for x, y in buys) / sum(x for x, _ in buys)) if buys else None
                if typ in "OA":
                    buys.append((qty, r.pe))
                cost1 = sum(x * y for x, y in buys) / sum(x for x, _ in buys)
                out.append((w, c, r.ts, r.rl, k, part, typ, qty, r.pe, a, b, nf, ep, side, t_open,
                            cost0, cost1))
    return pd.DataFrame(out, columns=["wallet", "cid", "ts", "rl", "k", "part", "typ", "qty", "pe",
                                      "q0", "q1", "n_fills", "ep", "side", "t_open", "cost0", "cost1"])


def test_position_replay_against_a_plain_loop(rec):
    ref = _reference_replay(rec["f"])
    got = rec["rows"].sort_values(["wallet", "cid", "k", "part"]).reset_index(drop=True)
    assert len(got) == len(ref) and set(ref.typ) == {"O", "A", "R"} and (ref.part == 1).any()
    for col in ("wallet", "cid", "ts", "rl", "k", "part", "typ", "n_fills", "ep", "side", "t_open"):
        assert (got[col].to_numpy() == ref[col].to_numpy()).all(), col
    for col in ("qty", "pe", "q0", "q1", "cost0", "cost1"):
        np.testing.assert_allclose(got[col].to_numpy(float), ref[col].to_numpy(float), rtol=1e-9,
                                   atol=1e-9, err_msg=col)
    assert rec["check"]["mismatches"] == 0 and rec["check"]["pairs"] == \
        rec["f"].groupby(["wallet", "cid"]).ngroups
    # the first opening trade of every pair, and the state after the last trade of each day
    ent = _read(rec["c"] / "entries.parquet")
    first = ref[(ref.ep == 1) & (ref.typ == "O")]
    assert len(ent) == len(first) == ent[["wallet", "cid"]].drop_duplicates().shape[0]
    e = ent.merge(first, on=["wallet", "cid"], suffixes=("", "_r"))
    assert (e.ts == e.ts_r).all() and (e.side == e.side_r).all()
    np.testing.assert_allclose(e.c_tok, np.where(e.side > 0, e.pe_r, 1 - e.pe_r))
    eod = _read(rec["c"] / "eod.parquet")
    last = ref.assign(d=ref.ts // DAY).groupby(["wallet", "cid", "d"]).tail(1)
    x = eod.merge(last, on=["wallet", "cid", "d"], suffixes=("", "_r"))
    assert len(x) == len(eod) == len(last)
    np.testing.assert_allclose(x.q, x.q1)
    np.testing.assert_allclose(x.avgc, x.cost1)
    assert (x.ep == x.ep_r).all() and (x.t_open == x.t_open_r).all()


def test_position_replay_hand_case(tmp_path):
    rows = [("a", "m", 100, "T", 1, 10.0, 0.40, 1),            # open long 10 at 0.40
            ("a", "m", 200, "T", 1, 10.0, 0.60, 1),            # add: entry price 0.50
            ("a", "m", 300, "M", -1, 5.0, 0.70, 1),            # reduce: entry price unchanged
            ("a", "m", DAY + 1, "T", -1, 25.0, 0.30, 2),       # through flat: close 15, open short 10
            ("a", "m", DAY + 2, "T", 1, 9.8, 0.20, 1),         # 0.2 share left: flat
            ("a", "m", DAY + 3, "M", -1, 0.1, 0.20, 1)]        # still below half a share: no position
    _write(_trades(rows), tmp_path / "f.parquet")
    positions.replay(tmp_path / "f.parquet", tmp_path)
    r = _read(tmp_path / "rows.parquet")
    assert r.typ.tolist() == ["O", "A", "R", "R", "O", "R"]
    assert r.qty.tolist() == pytest.approx([10, 10, 5, 15, 10, 9.8])
    assert r.ep.tolist() == [1, 1, 1, 1, 2, 2] and r.side.tolist() == [1, 1, 1, 1, -1, -1]
    assert r.cost1.tolist() == pytest.approx([0.4, 0.5, 0.5, 0.5, 0.3, 0.3])
    assert pd.isna(r.cost0[0]) and r.cost0[2] == pytest.approx(0.5) and pd.isna(r.cost0[4])
    assert r.q1.tolist() == pytest.approx([10, 20, 15, 0, -10, 0])
    assert r.n_fills.tolist() == [1, 1, 1, 2, 0, 1]
    eod = _read(tmp_path / "eod.parquet")
    assert eod.d.tolist() == [0, 1] and eod.q.tolist() == pytest.approx([15, 0])
    ent = _read(tmp_path / "entries.parquet")
    assert len(ent) == 1 and (ent.ts[0], ent.side[0], ent.c_tok[0]) == (100, 1, 0.4)


@pytest.mark.parametrize("first", [25.32, 25.319999999999997])
def test_half_a_share_is_a_position_whatever_the_last_digits(tmp_path, first):
    # -25.32 + 12.41 + 12.41 is -0.5; in floating point it is -0.5 or -0.4999999999999964
    rows = [("a", "m", 100, "T", -1, first, 0.21, 1), ("a", "m", 200, "T", 1, 12.41, 0.10, 1),
            ("a", "m", 300, "T", 1, 12.41, 0.08, 1), ("a", "m", 400, "T", 1, 0.2, 0.08, 1)]
    _write(_trades(rows), tmp_path / "f.parquet")
    positions.replay(tmp_path / "f.parquet", tmp_path)
    r = _read(tmp_path / "rows.parquet")
    assert r.typ.tolist() == ["O", "R", "R", "R"]
    assert r.q1.tolist() == pytest.approx([-25.32, -12.91, -0.5, 0])       # 0.3 of a share left: flat


def test_one_share_enters_the_panel_whatever_the_last_digits(tmp_path):
    assert 0.6 + 0.3 + 0.1 < 1
    rows = [("a", "m", 50, "M", 1, 0.6, 0.5, 1), ("a", "m", 60, "M", 1, 0.3, 0.5, 1),
            ("a", "m", 70, "M", 1, 0.1, 0.5, 1)]                            # one share, held throughout
    rows += [("a", "z", (d + 1) * DAY + 9, "T", 1, 1.0, 0.5, 1) for d in range(5)]
    rows += [("b", "m", d * DAY + 7, "T", -1, 1.0, 0.5, 1) for d in range(7)]
    f = _trades(rows)
    _write(f, tmp_path / "f.parquet")
    mk = pd.DataFrame({"cid": ["m", "z"], "t_last": [6 * DAY + 7, 5 * DAY + 9],
                       "category": ["Other"] * 2, "status": ["open"] * 2, "win_lab": [None, None],
                       "lab1": ["Yes"] * 2, "lab2": ["No"] * 2}).astype({"win_lab": "string"})
    _write(mk, tmp_path / "mk.parquet")
    px = f.assign(d=(f.ts // DAY).astype("int32")).groupby(["cid", "d"]).pe.last().rename("p")
    _write(px.reset_index(), tmp_path / "px.parquet")
    positions.replay(tmp_path / "f.parquet", tmp_path)
    acct = pd.DataFrame({"wallet": ["a", "b"], "wid": np.array([0, 1], np.int32), "main": True})
    _write(acct, tmp_path / "acct.parquet")
    panel.build(tmp_path, tmp_path, tmp_path / "acct.parquet")
    p = _read(tmp_path / "panel.parquet")
    assert p[(p.wid == 0) & (p.cid == "m")].d.tolist() == [1, 2, 3, 4, 5]


# -------------------------------------------------------------------------------------------- decision panel
def _reference_panel(rec):
    rows, px, mk = rec["rows"], rec["px"], rec["mk"]
    wid = dict(zip(rec["acct"].wallet, rec["acct"].wid, strict=True))
    out = {}
    pxd = {c: g.sort_values("d")[["d", "p"]].to_numpy() for c, g in px.groupby("cid")}
    for w, gw in rows.groupby("wallet"):
        active = sorted(set(gw[gw.rl == "T"].ts // DAY))
        for c, g in gw.groupby("cid"):
            g = g.sort_values(["k", "part"])
            days = sorted(set(g.ts // DAY))
            d_end = int(mk.loc[c, "t_last"] // DAY)
            for i, e in enumerate(days):
                st = g[g.ts // DAY == e].iloc[-1]              # state after the last trade of day e
                hi = days[i + 1] if i + 1 < len(days) else d_end
                if abs(round(st.q1, AMOUNT_DECIMALS)) < 1:
                    continue
                for d in active:
                    if not e + 1 <= d <= hi:
                        continue
                    before = pxd[c][pxd[c][:, 0] < d]
                    if not len(before):
                        continue
                    d_prev, p_prev = before[-1]
                    if not (0.05 <= round(p_prev, PRICE_DECIMALS) <= 0.95
                            and d - d_prev <= panel.MAX_STALE_DAYS):
                        continue
                    today = g[(g.ts // DAY == d) & (g.ep == st.ep)]
                    out[(wid[w], d, c)] = {
                        "q": st.q1, "avgc": st.cost1, "side": st.side, "p_prev": p_prev,
                        "age": d - st.t_open // DAY,
                        "p_close": pxd[c][pxd[c][:, 0] <= d][-1][1],
                        "sold_tk": int(((today.typ == "R") & (today.rl == "T")).any()),
                        "sold_mk": int(((today.typ == "R") & (today.rl == "M")).any()),
                        "add_tk": int(((today.typ == "A") & (today.rl == "T")).any()),
                        "add_mk": int(((today.typ == "A") & (today.rl == "M")).any()),
                        "payoff1": rec["payoff"][c], "d_end": d_end}
    return out


def test_decision_panel_against_a_plain_loop(rec):
    ref = _reference_panel(rec)
    got = _read(rec["c"] / "panel.parquet")
    assert len(got) == len(ref) > 300
    assert got[["sold_tk", "sold_mk", "add_tk", "add_mk"]].sum().min() > 0
    for r in got.itertuples():
        x = ref[(r.wid, r.d, r.cid)]
        for col in ("side", "age", "sold_tk", "sold_mk", "add_tk", "add_mk", "d_end"):
            assert getattr(r, col) == x[col], (col, r)
        for col in ("q", "avgc", "p_prev", "p_close"):
            assert getattr(r, col) == pytest.approx(x[col], rel=1e-9), (col, r)
        assert (x["payoff1"] is None) == bool(pd.isna(r.payoff1)), r
        assert x["payoff1"] is None or r.payoff1 == x["payoff1"]
    # the price of the sales made by own order that day
    r = got[got.sold_tk == 1].iloc[0]
    w = rec["acct"].set_index("wid").wallet[r.wid]
    t = rec["rows"]
    t = t[(t.wallet == w) & (t.cid == r.cid) & (t.ts // DAY == r.d) & (t.typ == "R") & (t.rl == "T")]
    assert r.sell_pe == pytest.approx((t.qty * t.pe).sum() / t.qty.sum())


def test_decision_panel_keeps_at_most_the_day_cap(tmp_path):
    n = panel.DAY_CAP + 40
    rows = [("a", "m", 50, "M", 1, 100.0, 0.5, 1)]                       # a position held throughout
    rows += [("a", "z", (d + 1) * DAY + 9, "T", 1, 1.0, 0.5, 1) for d in range(n)]   # an own order a day
    rows += [("b", "m", d * DAY + 7, "T", -1, 1.0, 0.5, 1) for d in range(n + 2)]    # keeps m priced
    f = _trades(rows)
    _write(f, tmp_path / "f.parquet")
    mk = pd.DataFrame({"cid": ["m", "z"], "t_last": [(n + 1) * DAY + 7, n * DAY + 9],
                       "category": ["Other"] * 2, "status": ["open"] * 2, "win_lab": [None, None],
                       "lab1": ["Yes"] * 2, "lab2": ["No"] * 2}).astype({"win_lab": "string"})
    _write(mk, tmp_path / "mk.parquet")
    px = f.assign(d=(f.ts // DAY).astype("int32")).groupby(["cid", "d"]).pe.last().rename("p")
    _write(px.reset_index(), tmp_path / "px.parquet")
    positions.replay(tmp_path / "f.parquet", tmp_path)
    acct = pd.DataFrame({"wallet": ["a", "b"], "wid": np.array([0, 1], np.int32), "main": True})
    _write(acct, tmp_path / "acct.parquet")
    panel.build(tmp_path, tmp_path, tmp_path / "acct.parquet")
    p = _read(tmp_path / "panel.parquet")
    a = p[(p.wid == 0) & (p.cid == "m")]
    assert len(a) == panel.DAY_CAP and a.d.is_unique and a.d.between(1, n).all()
    assert (a.q == 100).all() and (a.sold_tk == 0).all()


def test_gain_and_price_band_are_compared_after_rounding(tmp_path):
    assert 0.52 - 0.5 > 0.02 and 0.3 - 0.2 > 0.1 - 1e-12 and 1 - 0.9 < 0.1
    pn = pd.DataFrame({
        "wid": np.array([0, 0, 0, 0], np.int32), "d": np.array([5, 5, 5, 5], np.int32),
        "cid": ["m1", "m2", "m3", "m4"], "q": [10.0, 10.0, -10.0, 10.0],
        "avgc": [0.5, 0.5, 0.5, 0.5],
        "side": np.array([1, 1, -1, 1], np.int32), "age": np.array([3] * 4, np.int32),
        # a gain of exactly 0.02, one of 0.03, a short position with a loss of 0.02, a price of exactly 0.10
        "p_prev": [0.52, 0.53, 0.52, 1 - 0.9], "p_close": [0.5] * 4,
        "sold_tk": np.array([0] * 4, np.int8), "sold_mk": np.array([0] * 4, np.int8),
        "add_tk": np.array([0] * 4, np.int8), "add_mk": np.array([0] * 4, np.int8),
        "sell_pe": [np.nan] * 4, "add_pe": [np.nan] * 4, "payoff1": np.array([1] * 4, np.int8),
        "d_end": np.array([9] * 4, np.int32)})
    _write(pn, tmp_path / "panel.parquet")
    _write(pd.DataFrame({"wid": np.array([0], np.int32), "cls": ["human"]}), tmp_path / "acct.parquet")
    _write(pd.DataFrame({"cid": ["m1", "m2", "m3", "m4"], "mid": np.arange(4, dtype=np.int32)}),
           tmp_path / "mkid.parquet")
    p = panel.load(tmp_path / "panel.parquet", tmp_path / "acct.parquet", tmp_path / "mkid.parquet")
    p = p.sort_values("cidc")
    assert p.cidc.tolist() == [0, 1, 2, 3]                      # the price of 0.10 is inside [0.10, 0.90]
    assert p.g.tolist() == [0.02, 0.03, -0.02, -0.4] and p.gain.tolist() == [1, 1, 0, 0]
    assert (np.abs(p.g) <= 0.02).tolist() == [True, False, True, False]


# ---------------------------------------------------------------------------------------------- event table
def _reference_bets(rec):
    """Bets (first positions) of every account: start, side, stake and price of the first hour."""
    acct = rec["acct"].set_index("wallet")
    rows = rec["rows"]
    out = []
    for (w, c), g in rows[rows.ep == 1].groupby(["wallet", "cid"]):
        t_open = g.t_open.iloc[0]
        b = g[g.typ.isin(["O", "A"]) & (g.ts <= t_open + events.STAKE_WINDOW)]
        side = int(g.side.iloc[0])
        stake = float((b.qty * np.where(side > 0, b.pe, 1 - b.pe)).sum())
        if stake <= 0:
            continue
        pay = rec["payoff"][c]
        won = None if pay is None else (pay if side > 0 else 1 - pay)
        m = rec["mk"].loc[c]
        slug = m.slug if isinstance(m.slug, str) else ""
        out.append({"wid": int(acct.wid[w]), "cid": c, "t0": int(t_open), "side": side, "stake": stake,
                    "c": round(stake / b.qty.sum(), PRICE_DECIMALS), "W": won, "catg": m.cat2, "updown": "-updown-" in slug,
                    "t_unc": None if pd.isna(m.t_unc) else int(m.t_unc)})
    return pd.DataFrame(out)


def _mean(v):
    return float(np.mean(v)) if len(v) else math.nan


def _reference_events(rec):
    b = _reference_bets(rec)
    b["ret"] = b.W.astype(float) - b.c
    out = {}
    for wid, g in b.groupby("wid"):
        for i, e in g.iterrows():
            if not (events.PRICE_LO <= e.c <= events.PRICE_HI) or pd.isna(e.W) or e.t_unc is None \
                    or pd.isna(e.t_unc) or e.t0 > e.t_unc or e.t_unc + events.FOLLOW_UP > rec["t_end"]:
                continue
            tau, others = int(e.t_unc), g.drop(index=i)

            def win(lo, hi, o=others, e=e):
                x = o[(o.t0 > lo) & (o.t0 <= hi)]
                known = x.ret.dropna()
                return {"n": len(x), "c": _mean(x.c), "ls": _mean(np.log(x.stake)),
                        "lng": _mean(x.c < 0.2), "same": _mean(x.catg == e.catg), "ret": _mean(known)}

            post7, pre7 = win(tau, tau + 7 * DAY), win(tau - 7 * DAY, tau)
            post1, pre1, ent1 = win(tau, tau + DAY), win(tau - DAY, tau), win(e.t0 - DAY, e.t0)
            later = others[others.t0 > tau].sort_values(["t0", "cid"])
            nxt = later.iloc[0] if len(later) and later.t0.iloc[0] - tau <= events.FOLLOW_UP else None
            out[(wid, e.cid)] = {
                "W": e.W, "c_tok": e.c, "t0": e.t0, "updown": e.updown, "ret": e.W - e.c,
                "ls": math.log(e.stake), "n_post7": post7["n"], "any_post1": float(post1["n"] > 0),
                "any_pre1": float(pre1["n"] > 0), "any_ent1": float(ent1["n"] > 0),
                "ln_n7": math.log1p(post7["n"]), "ln_npre7": math.log1p(pre7["n"]),
                "c_post7": post7["c"], "c_pre7": pre7["c"], "lng_post7": post7["lng"],
                "ls_post7": post7["ls"], "ls_pre7": pre7["ls"], "same_post7": post7["same"],
                "same_pre7": pre7["same"], "ret_post7": post7["ret"],
                "back30": float(nxt is not None),
                "c_next": math.nan if nxt is None else nxt.c,
                "rel_ls_next": math.nan if nxt is None else math.log(nxt.stake) - math.log(e.stake),
                "same_next": math.nan if nxt is None else float(nxt.catg == e.catg), "tau": tau}
    return out


def test_event_table_against_a_plain_loop(rec):
    ref = _reference_events(rec)
    got = _read(rec["c"] / "ev2.parquet")
    cid = dict(zip(rec["mkid"].mid, rec["mkid"].cid, strict=True))
    assert len(got) == len(ref) > 150
    assert got.back30.nunique() == 2                 # some accounts never bet again
    for r in got.itertuples():
        x = ref[(r.wid, cid[r.mid])]
        assert (r.t0, r.updown, r.tau) == (x["t0"], x["updown"], x["tau"])
        for col in ("W", "c_tok", "ret", "ls", "n_post7", "any_post1", "any_pre1", "any_ent1", "ln_n7",
                    "ln_npre7", "c_post7", "c_pre7", "lng_post7", "ls_post7", "ls_pre7", "same_post7",
                    "same_pre7", "ret_post7", "back30", "c_next", "rel_ls_next", "same_next"):
            a, b = float(getattr(r, col)), float(x[col])
            assert (math.isnan(a) and math.isnan(b)) or a == pytest.approx(b, rel=2e-6, abs=2e-6), \
                (col, a, b, r.wid, cid[r.mid])
    for col in ("c_post7", "ret_post7", "same_next", "c_pre7"):       # both branches are exercised
        assert got[col].isna().any() and got[col].notna().any(), col


def test_a_price_of_exactly_a_fifth_is_not_below_a_fifth(tmp_path):
    assert 1 - 0.8 < 0.2                    # the price paid by a seller of the first outcome at 0.80
    c = tmp_path / "c00"
    c.mkdir()
    rows = [("a", "m1", 1000, "T", 1, 10.0, 0.40, 1),                  # the event: a bet that wins
            ("a", "m2", 2 * DAY, "T", -1, 1.0, 0.80, 1),               # a later bet paid exactly 0.20
            ("a", "m3", 3 * DAY, "T", 1, 1.0, 0.10, 1)]                # and one paid 0.10
    _write(_trades(rows), c / "f.parquet")
    mk = pd.DataFrame({
        "cid": ["m1", "m2", "m3"], "t_unc": [DAY, None, None], "t_first": [1000, 2 * DAY, 3 * DAY],
        "t_last": [DAY + 10, 50 * DAY, 50 * DAY], "cat2": ["Sports"] * 3, "slug": ["x", "y", "z"],
        "status": ["resolved", "open", "open"], "win_lab": ["Yes", None, None], "lab1": ["Yes"] * 3,
        "lab2": ["No"] * 3}).astype({"t_unc": "Int64", "win_lab": "string"})
    _write(mk, tmp_path / "mk.parquet")
    rounds.market_ids(tmp_path / "mk.parquet", tmp_path / "mkid.parquet")
    positions.replay(c / "f.parquet", c)
    acct = pd.DataFrame({"wallet": ["a"], "wid": np.array([0], np.int32), "cls": ["human"], "main": [True]})
    _write(acct, c / "acct.parquet")
    events.build(c, tmp_path, c / "acct.parquet", c / "ev.parquet", tmp_path / "mkid.parquet",
                 t_end=50 * DAY)
    ev = _read(c / "ev.parquet")
    assert len(ev) == 1 and ev.n_post7[0] == 2
    assert ev.lng_post7[0] == pytest.approx(0.5) and ev.c_next[0] == pytest.approx(0.2)


def test_past_only_controls_against_a_plain_loop(rec):
    got = _read(rec["c"] / "ev2.parquet")
    assert (got.sort_values(["wid", "t0", "mid"]).index == got.index).all()
    seen = 0
    for _, g in got.groupby("wid"):
        for r in g.itertuples():
            settled = g[g.tau < r.t0]
            earlier = g[g.t0 < r.t0]
            assert r.past1 == float(len(settled) > 0) and r.first == (len(earlier) == 0)
            assert r.ln_npast == pytest.approx(math.log1p(len(settled)), rel=1e-6)
            assert r.past == pytest.approx(settled.ret.mean() if len(settled) else 0.0, abs=2e-6)
            if len(earlier):
                assert r.rel_past == pytest.approx(r.ls - earlier.ls.mean(), abs=2e-5)
            else:
                assert math.isnan(r.rel_past)
            seen += len(settled) > 0
    assert seen > 20


# ---------------------------------------------------------------------------------------------- round bets
def test_round_table_and_bets_against_a_plain_loop(rec):
    rt = _read(rec["dir"] / "rounds.parquet").set_index("cid")
    mk = rec["mk"]
    seq = mk[mk.slug.fillna("").str.startswith("btc-updown-5m-")].copy()
    seq["t_start"] = seq.slug.str.rsplit("-", n=1).str[1].astype(int)
    seq = seq.sort_values("t_start")
    up = {r.t_start: (None if pd.isna(r.win_lab) else int(r.win_lab == "Up"))
          for r in seq.itertuples()}
    want = {}
    for r in seq.itertuples():
        if up[r.t_start] is None or up.get(r.t_start - 300) is None:
            continue                            # no result, or no result of the round just before
        n, t = 0, r.t_start - 300
        while up.get(t) is not None and up[t] == up[r.t_start - 300]:
            n, t = n + 1, t - 300
        want[r.Index] = n if up[r.t_start - 300] else -n
    assert rt.streak.to_dict() == want and len(want) > 60 and rt.streak.abs().max() >= 3
    assert (rt.h == 300).all() and rt.rnd.tolist() == list(range(len(rt)))
    # bets: the first opening trade of an account in a round, by its own order, inside the window
    ent = _read(rec["c"] / "entries.parquet")
    wid = dict(zip(rec["acct"].wallet, rec["acct"].wid, strict=True))
    ref = {}
    for e in ent.itertuples():
        if e.cid in rt.index and e.rl == "T" and 0 <= e.ts - rt.t_start[e.cid] < 300:
            ref[(wid[e.wallet], int(rt.rnd[e.cid]))] = (e.ts - rt.t_start[e.cid], e.side, e.c_tok)
    got = _read(rec["c"] / "bets.parquet")
    assert len(got) == len(ref) > 100
    for r in got.itertuples():
        t_rel, side, c_tok = ref[(r.wid, r.rnd)]
        assert (r.t_rel, r.side) == (t_rel, side) and r.c_tok == pytest.approx(c_tok, rel=1e-6)
        assert r.streak == rt.streak.iloc[r.rnd] and r.up == rt.up.iloc[r.rnd] and r.h15 == 0
    # rows.parquet also holds trades outside the window and resting fills: they are not bets
    n_first = sum(e.cid in rt.index for e in ent.itertuples())
    assert n_first > len(got)


# ----------------------------------------------------------------------------- tests run end to end, small
def test_every_test_runs_on_the_synthetic_record(rec, tmp_path):
    d, c = rec["dir"], rec["c"]
    n = classify.certain_list(d)
    assert n == len(_read(d / "sure_wid.parquet"))
    r = panel.tests(f"{d}/c*/panel.parquet", f"{d}/c*/acct.parquet", d / "mkid.parquet",
                    tmp_path / "h12.json")
    assert r["rows"] > 0 and json.loads((tmp_path / "h12.json").read_text())["band"] == [0.1, 0.9]
    ex = panel.tests(f"{d}/c*/panel.parquet", f"{d}/c*/acct.parquet", d / "mkid.parquet",
                     tmp_path / "h12x.json", gap_mk=d / "mk.parquet")
    assert ex["rows"] == r["rows"]                # no market of this record spans the absent day
    panel.twoway(f"{d}/c*/panel.parquet", f"{d}/c*/acct.parquet", d / "mkid.parquet",
                 tmp_path / "tw.json")
    events.tests(f"{c}/ev2.parquet", tmp_path / "h34.json", all_markets=True)
    events.cluster_check(f"{c}/ev2.parquet", tmp_path / "cl.json")
    h5 = rounds.tests(f"{c}/bets.parquet", d / "rounds.parquet", tmp_path / "h5.json",
                      certain=d / "sure_wid.parquet")
    assert h5["rounds"] == len(_read(d / "rounds.parquet"))
    rep = pipeline.compare_json(json.loads((tmp_path / "h5.json").read_text()), h5)
    assert not rep["different"] and not rep["structure"] and rep["values"] > 10


def test_exclusions_of_the_first_record(tmp_path):
    mk = pd.DataFrame({"cid": ["spans", "before", "after"],
                       "t_first": [records.GAP_T0 - 5, records.GAP_T0 - 9, records.GAP_T1],
                       "t_last": [records.GAP_T1, records.GAP_T0 - 1, records.GAP_T1 + 9]})
    fee = pd.DataFrame({"cid": ["before", "after"], "n_fee": [0, 3]})
    _write(mk, tmp_path / "mk.parquet")
    _write(fee, tmp_path / "fee.parquet")
    g = records.GAP_DAY
    p = pd.DataFrame({"cid": ["spans", "spans", "before", "after"], "d": [g - 1, g, g - 3, g + 2]})
    con = duckdb.connect()
    con.register("p", p)
    kept = con.sql("SELECT cid, d FROM p WHERE TRUE"
                   + panel.exclusion_sql(tmp_path / "mk.parquet", tmp_path / "fee.parquet")).fetchall()
    assert sorted(kept) == [("before", g - 3), ("spans", g - 1)]
    assert pd.Timestamp(records.GAP_T0, unit="s").strftime("%Y-%m-%d %H:%M:%S") == \
        "2025-09-30 00:00:00" and records.GAP_T0 // DAY == g and records.GAP_T1 - records.GAP_T0 == DAY


# -------------------------------------------------------------------------------------------------- pipeline
def test_compare_json_tolerates_rounding_only():
    a = {"x": [1.0, {"y": 2.0, "z": None}], "n": 5, "s": "a", "nan": math.nan}
    same = {"x": [1.0 + 1e-13, {"y": 2.0, "z": None}], "n": 5, "s": "a", "nan": math.nan}
    assert pipeline.compare_json(a, same)["different"] == []
    r = pipeline.compare_json(a, {"x": [1.001, {"y": 2.0}], "n": 6, "s": "b", "nan": 1.0, "new": 1})
    assert len(r["different"]) == 4 and len(r["structure"]) == 2


def test_test_plan_of_each_record(tmp_path):
    v1 = pipeline.test_jobs(pipeline.Record(tmp_path, "v1"))
    v2 = pipeline.test_jobs(pipeline.Record(tmp_path, "v2"))
    assert [j.name for j in v1 if j.name not in {j.name for j in v2}] == ["h12_all"]
    main = next(j for j in v1 if j.name == "h12_main")
    assert "--fee-mk" in main.args and "--gap-mk" in main.args
    assert not any("--fee-mk" in j.args for j in v2)
    assert not any("--fee-mk" in j.args for j in v1 if j.name == "h12_all")
    assert all("--certain" in j.args for j in v2 if j.name.endswith("_sure"))
    with pytest.raises(ValueError, match="record kind"):
        pipeline.Record(tmp_path, "v3")


def test_group_chain_and_tests_through_the_step_processes(rec, tmp_path, monkeypatch):
    """The per-group chain run as separate processes gives the files the library calls gave."""
    monkeypatch.setattr(pipeline, "_scope_ok", False)          # no memory ceiling inside the test
    d = tmp_path / "v2"
    (d / "f" / "k=0").mkdir(parents=True)
    for name in ("mk", "px", "mkid", "rounds"):
        (d / f"{name}.parquet").write_bytes((rec["dir"] / f"{name}.parquet").read_bytes())
    half = len(rec["f"]) // 2                                   # the trade table in two pieces
    _write(rec["f"].iloc[:half], d / "f" / "k=0" / "a.parquet")
    _write(rec["f"].iloc[half:], d / "f" / "k=0" / "b.parquet")
    r = pipeline.Record(d, "v2")
    assert pipeline.build_classes(r, [0], jobs=1, stagger_s=0) == {0: True}
    assert r.done() == [0] and not (d / "f" / "k=0").exists() and pipeline.check_outputs(r) == 0
    assert not (r.class_dir(0) / "rows.parquet").exists()
    for name in ("acct", "panel", "ev", "bets", "anchors", "sig"):
        a = _read(r.class_dir(0) / f"{name}.parquet")
        b = _read(rec["c"] / f"{name}.parquet")
        key = [c for c in ("wallet", "wid", "d", "cid", "mid", "rnd") if c in a.columns]
        a, b = (x.sort_values(key).reset_index(drop=True) for x in (a, b))
        pd.testing.assert_frame_equal(a, b, check_exact=False, rtol=1e-9)
    assert (r.class_dir(0) / "sig_even.parquet").exists()       # half-samples in the first groups
    status = pipeline.run_tests(r, only=["h12_main", "h34", "h5_sure"], jobs=2)
    assert status == {"past_c00": 0, "certain": 0, "h12_main": 0, "h34": 0, "h5_sure": 0}
    assert (r.class_dir(0) / "ev2.parquet").exists() and r.certain.exists()
    assert json.loads((r.results / "h12_main.json").read_text())["rows"] > 0
    assert "rounds with a known previous result" in (r.results / "h5_sure.txt").read_text()
