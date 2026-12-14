"""Tests for the manipulation test of the fee exemption (`intellifi.exemption`).

Run with `.venv/bin/python tests/test_exemption.py` or pytest."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import duckdb                                   # noqa: E402
import pandas as pd                             # noqa: E402
from intellifi import correction as C           # noqa: E402
from intellifi import exemption as X            # noqa: E402


def _state(rows, alpha=X.ALPHA, stale=C.STALE):
    """rows: (token, wallet, price, fee) in one three-outcome family, one second apart."""
    n = len(rows)
    arr = lambda i, t: np.array([r[i] for r in rows], dtype=t)          # noqa: E731
    return X._run_state_loop(np.zeros(n, dtype=np.int64), arr(0, np.int64), arr(1, np.int64),
                             np.arange(n, dtype=np.int64), arr(2, np.float64), arr(3, np.float64),
                             {0: 3}, 4, C.HIGH, C.LOW, C.MIN_CAND, stale, alpha)


def test_a_small_trade_opens_a_gap_and_the_next_trade_is_exempt():
    rows = [(0, 0, 0.33, 0.0), (1, 0, 0.33, 0.0), (2, 0, 0.34, 0.0),   # sum 1.00, no episode
            (2, 1, 0.42, 0.05),      # five shares in the thin outcome: sum 1.08, an episode opens
            (0, 1, 0.30, 105.0),     # the large sale: sum 1.05, narrows the gap inside the episode
            (1, 2, 0.29, 3.0)]       # sum 1.01: narrows again and closes the episode
    L = _state(rows)
    assert L["opener"].tolist() == [False, False, False, True, False, False]
    assert L["exempt"].tolist() == [False, False, False, False, True, True]
    assert L["ep"].tolist() == [-1, -1, -1, 0, 0, 0]
    assert L["ep_open"].tolist() == [3] and L["ep_close"].tolist() == [5] and L["n_ep"] == 1
    assert abs(L["Sb"][4] - 1.08) < 1e-12 and abs(L["Sa"][4] - 1.05) < 1e-12 and np.isnan(L["Sb"][2])
    assert L["prevp"][3] == 0.34 and L["nextp"][2] == 0.42 and np.isnan(L["nextp"][3])
    # the plain rule waives the whole 105; either budget variant waives 0.75 x the 0.05 the opening trade paid
    assert abs(L["wA"][4] - 0.0375) < 1e-12 and abs(L["wB"][4] - 0.0375) < 1e-12
    assert L["wA"][5] == 0.0 and L["wB"][5] == 0.0


def test_a_trader_who_widens_the_gap_itself_cannot_get_back_more_than_alpha_of_its_fees():
    rows = [(0, 0, 0.33, 0.0), (1, 0, 0.33, 0.0), (2, 0, 0.34, 0.0),
            (2, 1, 0.42, 40.0),      # a wash trade paying 40 in fees opens the gap
            (2, 1, 0.47, 60.0),      # a second one widens it: 100 paid in all
            (0, 1, 0.20, 500.0)]     # the trade the trader wants exempt carries a fee of 500
    L = _state(rows)
    assert L["exempt"][5] and abs(L["wA"][5] - 75.0) < 1e-12 and abs(L["wB"][5] - 75.0) < 1e-12


def test_budget_of_a_closed_gap_is_not_carried_into_the_next_one():
    rows = [(0, 0, 0.33, 0.0), (1, 0, 0.33, 0.0), (2, 0, 0.34, 0.0),
            (2, 1, 0.44, 100.0),     # sum 1.10: opens, budget 75
            (2, 2, 0.35, 1.0),       # sum 1.01: narrows, takes 1, closes the episode
            (2, 3, 0.41, 0.02),      # sum 1.07: a new episode, opened by a trade paying 0.02
            (0, 3, 0.30, 50.0)]      # sum 1.04: exempt under the plain rule
    L = _state(rows)
    assert L["exempt"][6] and L["n_ep"] == 1 and len(L["ep_open"]) == 2
    assert abs(L["wA"][4] - 1.0) < 1e-12 and abs(L["wB"][4] - 1.0) < 1e-12
    assert abs(L["wA"][6] - 0.015) < 1e-12 and abs(L["wB"][6] - 0.015) < 1e-12


def _toy(seed=11, n=6000):
    rng = np.random.default_rng(seed)
    fam = np.sort(rng.integers(0, 8, n))
    df = pd.DataFrame({
        "fid": fam, "tid": fam * 10 + rng.integers(0, 4, n), "wid": rng.integers(0, 50, n),
        "ts": rng.integers(0, 400_000, n), "price": np.round(rng.uniform(0.05, 0.45, n), 2),
        "shares": np.round(rng.uniform(1, 900, n), 2),
        "fee": np.round(rng.uniform(0, 3, n), 4), "is_buy": rng.integers(0, 2, n).astype(bool),
        "yes_won": (rng.integers(0, 4, n) == 0).astype(float)})
    df["usdc"] = df.price * df.shares
    df = df.sort_values(["fid", "ts"], kind="stable").reset_index(drop=True)
    df["block_number"] = df.ts
    df["evt_index"] = np.arange(n)
    return df


def test_the_pass_equals_the_cost_replay_and_the_independent_sums():
    df = _toy()
    pnl = np.where(df.is_buy, -df.usdc, df.usdc) + np.where(df.is_buy, df.shares, -df.shares) * df.yes_won
    ncand = df.groupby("fid").tid.nunique().to_dict()
    for stale in (C.STALE, 20_000):                     # the second value makes many trades stale
        args = (df.fid.to_numpy(np.int64), df.tid.to_numpy(np.int64), df.wid.to_numpy(np.int64),
                df.ts.to_numpy(np.int64), df.price.to_numpy(float))
        ref = C._run_money_loop(*args, df.usdc.to_numpy(float), df.fee.to_numpy(float), pnl, ncand, 50,
                                C.HIGH, C.LOW, C.MIN_CAND, stale)
        L = X._run_state_loop(*args, df.fee.to_numpy(float), ncand, 50, C.HIGH, C.LOW, C.MIN_CAND, stale, X.ALPHA)
        assert (L["n_scored"], L["n_corr"], L["n_anti"], L["n_ep"]) == \
               (ref["n_scored"], ref["n_corr"], ref["n_anti"], ref["n_ep"])
        assert int(L["exempt"].sum()) == ref["tot"]["episode"][0] > 0
        assert abs(df.fee.to_numpy()[L["exempt"]].sum() - ref["tot"]["episode"][2]) < 1e-9
        assert L["ep_wins"].tolist() == ref["ep_wins"]
        idx, sb, sa = X.recompute_sums(args[0], args[1], args[3], args[4], ncand, list(ncand), stale=stale)
        assert np.isnan(L["Sa"]).sum() > 0
        assert len(idx) == len(df)
        assert np.array_equal(np.isnan(sb), np.isnan(L["Sb"][idx])) and np.array_equal(np.isnan(sa), np.isnan(L["Sa"][idx]))
        assert np.nanmax(np.abs(sb - L["Sb"][idx])) < 1e-9 and np.nanmax(np.abs(sa - L["Sa"][idx])) < 1e-9
        fee = df.fee.to_numpy()
        assert np.all(L["wA"] <= fee + 1e-12) and np.all(L["wB"] <= fee + 1e-12)
        assert np.all(L["wA"][~L["exempt"]] == 0) and np.all(L["wB"][~L["exempt"]] == 0)


def test_abuse_test_reconciles_with_the_cost_replay():
    df = _toy()
    con = duckdb.connect()
    con.register("df", df)
    con.execute("CREATE TABLE C AS SELECT * FROM df")
    ref = C.corrective_trade_fees(con, 1e6, 2e5)
    R = X.abuse_test(con, 1e6, ref=ref)
    assert R["reconciles"] and all(R["internal_consistency"].values())
    g = R["guards"]
    assert abs(g["plain_exemption"]["fees_waived"] - ref["rules"]["episode"]["fee"]) < 1e-9
    for k, v in g.items():
        assert v["fees_waived"] <= g["plain_exemption"]["fees_waived"] + 1e-9, k
    for name in ("A", "B"):
        b = R["budget_variants"][name]
        assert b["never_exceeds_budget_in_any_family"]
        assert b["fees_waived"] <= b["most_it_can_ever_waive"] + 1e-9
        assert b["fees_waived"] <= g["plain_exemption"]["fees_waived"] + 1e-9
    lev = R["leverage"]
    assert abs(lev["fees_waived_total"] - ref["rules"]["episode"]["fee"]) < 1e-9
    assert sum(v["episodes"] for v in lev["by_cost_of_the_opening_trade"].values()) == R["openings"]["n"]
    bad = dict(ref); bad["episodes"] = ref["episodes"] + 1
    assert X.abuse_test(con, 1e6, ref=bad)["reconciles"] is False


def test_flags_follow_from_the_definition_and_ties_are_the_only_disagreement():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "s64", Path(__file__).resolve().parents[1] / "scripts" / "64_exemption_abuse_test.py")
    s64 = importlib.util.module_from_spec(spec); spec.loader.exec_module(s64)
    df = _toy()                                         # prices on a 0.01 grid: many gaps sit exactly on 0.05
    con = duckdb.connect()
    con.register("df", df)
    con.execute("CREATE TABLE C AS SELECT * FROM df")
    for rnd in (False, True):
        R = X.abuse_test(con, 1e6, return_arrays=True, round_gaps=rnd)
        assert all(R["internal_consistency"].values())
        v = s64.verify(R["_arrays"], 8, 1, rnd=rnd)
        assert v["families"] == 8 and v["trades"] == len(df) and v["largest_difference_in_a_sum"] < 1e-9
        assert v["flags_from_the_definition_on_the_pass_sums_that_differ"] == {"opening": 0, "exempt": 0}
        assert v["trades_with_a_gap_exactly_on_a_threshold"] > 0
        if rnd:                                         # rounded: the two methods agree on every trade
            assert v["flags_from_the_recomputed_sums_that_differ"] == {"opening": 0, "exempt": 0} and v["agrees"]


def test_rounding_treats_a_gap_of_exactly_five_cents_as_not_exceeding_it():
    rows = [(0, 0, 0.35, 0.0), (1, 0, 0.35, 0.0), (2, 0, 0.35, 0.0),   # sum 1.05: gap of exactly 5 cents
            (0, 1, 0.34, 1.0)]                                         # sum 1.04
    L = _state(rows)
    R = X._run_state_loop(np.zeros(4, dtype=np.int64), np.array([0, 1, 2, 0]), np.array([0, 0, 0, 1]),
                          np.arange(4, dtype=np.int64), np.array([0.35, 0.35, 0.35, 0.34]),
                          np.array([0.0, 0.0, 0.0, 1.0]), {0: 3}, 4, C.HIGH, C.LOW, C.MIN_CAND, C.STALE, X.ALPHA,
                          rnd=True)
    assert not R["opener"].any() and not R["exempt"].any()            # 5 cents is not more than 5 cents
    assert L["opener"].sum() in (0, 1)                                 # unrounded: decided by float rounding


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("ok", name)
