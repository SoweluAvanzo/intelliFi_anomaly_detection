"""Tests for the money pass over corrective trades (`intellifi.correction`).

Run with `.venv/bin/python tests/test_corrective_trade_fees.py` or pytest."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import duckdb                                   # noqa: E402
import pandas as pd                             # noqa: E402
from intellifi import correction as C           # noqa: E402


def _loop(rows):
    """rows: (token, wallet, price, usdc, fee, pnl) in one three-outcome family, one second apart."""
    n = len(rows)
    arr = lambda i, t: np.array([r[i] for r in rows], dtype=t)          # noqa: E731
    return C._run_money_loop(np.zeros(n, dtype=np.int64), arr(0, np.int64), arr(1, np.int64),
                             np.arange(n, dtype=np.int64), arr(2, np.float64), arr(3, np.float64),
                             arr(4, np.float64), arr(5, np.float64), {0: 3}, 3, C.HIGH, C.LOW, C.MIN_CAND, C.STALE)


def test_episode_money_is_attributed_to_the_right_rule():
    rows = [(0, 0, 0.30, 10, 0.1, 1.0),      # the three opening prices sum to 0.90: an episode opens
            (1, 0, 0.30, 10, 0.1, 1.0),
            (2, 0, 0.30, 10, 0.1, 1.0),
            (0, 1, 0.36, 100, 2.0, 5.0),     # gap 0.10 -> 0.04: narrows a gap above HIGH, inside the episode
            (1, 2, 0.33, 50, 1.0, 3.0),      # gap 0.04 -> 0.01: narrows a gap above LOW only, closes the episode
            (2, 2, 0.20, 70, 1.5, -4.0)]     # gap 0.01 -> 0.11: widens it
    L = _loop(rows)
    t = L["tot"]
    assert (L["n_scored"], L["n_corr"], L["n_anti"], L["n_ep"]) == (3, 2, 1, 1)
    assert t["any"][:4] == [2, 150.0, 3.0, 8.0]
    assert t["gap_low"][:4] == [2, 150.0, 3.0, 8.0]
    assert t["gap_high"][:4] == [1, 100.0, 2.0, 5.0]
    assert t["episode"][:4] == [2, 150.0, 3.0, 8.0]
    assert abs(t["any"][4] - 0.09) < 1e-12 and abs(t["gap_high"][4] - 0.06) < 1e-12
    assert L["anti"][:4] == [1, 70.0, 1.5, -4.0] and abs(L["anti"][4] - 0.10) < 1e-12
    assert L["ep_wins"] == [0, 1, 0]                      # the wallet with the larger narrowing closes the episode
    assert L["w_fee"]["episode"] == [0.0, 2.0, 1.0] and L["w_fee"]["gap_high"] == [0.0, 2.0, 0.0]


def test_incomplete_family_is_not_scored():
    L = _loop([(0, 0, 0.30, 10, 0.1, 1.0), (1, 1, 0.30, 10, 0.1, 1.0), (0, 2, 0.60, 10, 0.1, 1.0)])
    assert L["n_scored"] == 0 and L["tot"]["any"][0] == 0 and L["n_ep"] == 0


def _toy_table(con, seed=7, n=4000):
    rng = np.random.default_rng(seed)
    fam = rng.integers(0, 6, n)
    df = pd.DataFrame({
        "fid": fam, "tid": fam * 10 + rng.integers(0, 4, n), "wid": rng.integers(0, 40, n),
        "ts": np.sort(rng.integers(0, 200_000, n)), "price": np.round(rng.uniform(0.05, 0.45, n), 2),
        "usdc": np.round(rng.uniform(1, 500, n), 2), "shares": np.round(rng.uniform(1, 900, n), 2),
        "fee": np.round(rng.uniform(0, 3, n), 4), "is_buy": rng.integers(0, 2, n).astype(bool),
        "yes_won": (rng.integers(0, 4, n) == 0).astype(float),
        "block_number": np.arange(n), "evt_index": np.zeros(n, dtype=np.int64)})
    df["wallet"] = "w" + df.wid.astype(str)
    con.register("toy", df)
    con.execute("CREATE OR REPLACE TABLE C AS SELECT * FROM toy")
    return df


def test_reconciles_with_attribute_on_random_trades():
    con = duckdb.connect()
    df = _toy_table(con)
    with tempfile.TemporaryDirectory() as d:
        prefix = str(Path(d) / "toy")
        info = C.attribute(con, prefix)
        res = C.corrective_trade_fees(con, platform_fees=1e6, rebate_pool=2e5, ref_prefix=prefix)
    assert res["reconciles"] is True
    assert res["episodes"] == info["episodes"] and res["episodes"] > 0
    a = res["all_negrisk_taker_trades"]
    assert a["n"] == len(df) and abs(a["usdc"] - df.usdc.sum()) < 1e-6 and abs(a["fee"] - df.fee.sum()) < 1e-6
    r = res["rules"]
    # nested definitions: every episode or gap trade is also a narrowing trade
    assert r["any"]["n"] >= r["gap_low"]["n"] >= r["gap_high"]["n"] and r["any"]["n"] >= r["episode"]["n"] > 0
    assert abs(r["episode"]["pct_of_platform_fees"] - 100 * r["episode"]["fee"] / 1e6) < 1e-12
    assert abs(r["episode"]["pct_of_rebate_pool"] - 100 * r["episode"]["fee"] / 2e5) < 1e-12
    assert 0 <= r["episode"]["reach"]["share_to_episode_closers_pct"] <= 100


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok  ", t.__name__)
    print(f"{len(tests)} tests passed")
