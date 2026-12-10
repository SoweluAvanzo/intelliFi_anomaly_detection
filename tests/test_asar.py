"""Hand-checked properties of the ASAR model functions. Run with pytest, or directly:
    .venv/bin/python tests/test_asar.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from intellifi import asar  # noqa: E402


def test_allocate_reproduces_the_reference_example():
    # three makers, 10,000 USDC each; takers win 50 %, 95 %, 65 % of the dollars traded against them
    g = pd.DataFrame({"n_fills": [1, 1, 1], "volume_usdc": [1e4] * 3, "scored_usdc": [1e4] * 3,
                      "taker_win_usdc": [5000.0, 9500.0, 6500.0]}, index=["A", "B", "C"])
    out = asar.allocate(g, pool=147.0)
    assert np.allclose(out["cp_winrate"], [0.50, 0.95, 0.65])
    assert np.allclose(out["new_rebate_vw"], [35.0, 66.5, 45.5])
    assert np.isclose(out["new_rebate_vw"].sum(), 147.0)


def test_tilted_allocation_example_and_budget():
    base = pd.Series({"A": 70.0, "B": 7.0, "C": 70.0})          # today's fee-based rebates
    mult = pd.Series({"A": 1.0, "B": 1.0, "C": 2.0})            # only C is picked off
    new = asar.allocate_tilted(base, mult, 147.0)
    assert np.allclose(new.round(2), [47.42, 4.74, 94.84])
    assert np.isclose(new.sum(), 147.0)
    # a maker with no fee base receives nothing, whatever its multiplier
    z = asar.allocate_tilted(pd.Series({"A": 70.0, "Z": 0.0}), pd.Series({"A": 1.0, "Z": 2.0}), 100.0)
    assert z["Z"] == 0.0 and np.isclose(z["A"], 100.0)


def test_multiplier_bounds_shrinkage_and_symmetry():
    adv = pd.Series([-0.02, -0.0025, 0.0, 0.0025, 0.005, 0.05, np.nan])
    n = pd.Series([1e9] * 7)
    one = asar.markout_multiplier(adv, n, adv_cap=0.005, beta=1.0, k=1000)
    assert np.allclose(one, [1, 1, 1, 1.5, 2, 2, 1], atol=1e-5)
    sym = asar.markout_multiplier(adv, n, adv_cap=0.005, beta=0.5, k=1000, symmetric=True)
    assert np.allclose(sym, [0.5, 0.75, 1, 1.25, 1.5, 1.5, 1], atol=1e-5)
    # few fills: the tilt is shrunk by n / (n + k); no fills: no tilt
    few = asar.markout_multiplier(pd.Series([0.005, 0.005, 0.005]), pd.Series([1000.0, 0.0, np.nan]), 0.005, 1.0, 1000)
    assert np.allclose(few, [1.5, 1.0, 1.0])


def test_symmetric_rule_gives_nothing_for_splitting_an_account():
    # one maker with a favourable and an adverse half; splitting them across two accounts
    cap, beta, n = 0.005, 0.5, pd.Series([1e9, 1e9])
    fee = pd.Series([100.0, 100.0]); adv = pd.Series([-0.004, 0.004])
    split_sym = (fee * asar.markout_multiplier(adv, n, cap, beta, 0, symmetric=True)).sum()
    whole_sym = fee.sum() * asar.markout_multiplier(pd.Series([0.0]), pd.Series([1e9]), cap, beta, 0, symmetric=True)[0]
    assert np.isclose(split_sym, whole_sym)
    split_one = (fee * asar.markout_multiplier(adv, n, cap, 1.0, 0)).sum()
    whole_one = fee.sum() * asar.markout_multiplier(pd.Series([0.0]), pd.Series([1e9]), cap, 1.0, 0)[0]
    assert split_one > whole_one                                  # the one-sided floor pays for the split


def test_benchmark_is_leave_one_out_and_removes_a_price_artifact():
    # two price cells; clipping makes the favourite cell look 0.3 c more adverse for EVERY maker
    rng = np.random.default_rng(7)
    rows = []
    for w in range(200):
        fav_share = rng.uniform(0.0, 1.0)                         # makers differ only in price mix
        for pbin, bias, share in ((3, -0.004, 1 - fav_share), (21, -0.001, fav_share)):
            den = 1000.0 * share
            rows.append({"wallet": f"w{w}", "pbin": pbin, "fr": 7, "den": den,
                         "num": den * (bias + rng.normal(0, 1e-5))})
    c = asar.relative_adverse_cells(pd.DataFrame(rows))
    g = c.groupby("wallet")[["num", "excess", "den"]].sum()
    raw, rel = g["num"] / g["den"], g["excess"] / g["den"]
    fav = pd.DataFrame(rows).query("pbin == 21").set_index("wallet")["den"] / 1000.0
    assert raw.corr(fav.reindex(raw.index)) > 0.99                # raw clipped score = price mix
    assert abs(rel.corr(fav.reindex(rel.index))) < 0.2            # benchmarked score is not
    assert rel.abs().max() < 1e-4
    # leave-one-out: with two makers in a cell each is benchmarked against the other alone
    two = pd.DataFrame({"wallet": ["a", "b"], "pbin": [1, 1], "fr": [7, 7], "num": [2.0, 6.0], "den": [1.0, 2.0]})
    t = asar.relative_adverse_cells(two).set_index("wallet")
    assert np.isclose(t.loc["a", "bench"], 3.0) and np.isclose(t.loc["b", "bench"], 2.0)
    assert np.isclose(t.loc["a", "excess"], 2.0 - 3.0 * 1.0) and np.isclose(t.loc["b", "excess"], 6.0 - 2.0 * 2.0)
    # a maker alone in its cell has no benchmark and is left unscored
    alone = asar.relative_adverse_cells(pd.DataFrame({"wallet": ["a"], "pbin": [1], "fr": [7], "num": [1.0], "den": [1.0]}))
    assert alone["bench"].isna().all()


def test_split_reliability_separates_a_trait_from_noise():
    rng = np.random.default_rng(11)
    n = 5000
    trait = rng.normal(0, 1, n)
    df = pd.DataFrame({"den_a": 1.0, "den_b": 1.0,
                       "trait_a": trait + rng.normal(0, 0.3, n), "trait_b": trait + rng.normal(0, 0.3, n),
                       "noise_a": rng.normal(0, 1, n), "noise_b": rng.normal(0, 1, n)})
    r = asar.split_reliability(df, "a", "b", {"trait": ("trait", "den", 1.0), "noise": ("noise", "den", 1.0)},
                               pd.Series(True, index=df.index))
    assert r["trait"]["spearman"] > 0.85 and abs(r["noise"]["spearman"]) < 0.05
    assert r["n_makers"] == n


def test_self_matched_trade_never_recovers_its_fee():
    rng = np.random.default_rng(3)
    n = 2000
    rho = rng.choice([0.20, 0.25], n)
    fee = rng.lognormal(3, 2, n)
    base = rho * fee
    for symmetric, beta in ((False, 1.0), (True, 0.5)):
        mult = asar.markout_multiplier(pd.Series(rng.normal(0, 0.004, n)), pd.Series(rng.integers(0, 50000, n).astype(float)),
                                       0.005, beta, 300, symmetric=symmetric)
        new = asar.allocate_tilted(pd.Series(base), mult, base.sum())
        norm = float((base * mult).sum() / base.sum())
        assert (new / fee).max() <= 0.25 * (1 + beta) / norm + 1e-12
        assert (new / fee).max() < 1.0


def test_score_raising_bound():
    b = asar.score_raising_cost_gain(cap=0.005, clip=0.01, bench_min=-0.005, rho=0.25, beta=0.5, symmetric=True)
    assert np.isclose(b["c_eff"], 0.015)
    # at the bottom of the band: cap (1 - rho (1 - beta)) / ((c_eff + cap) rho beta) = 0.005 * 0.875 / (0.02 * 0.125)
    assert np.isclose(b["min_cost_over_gain"], 0.005 * 0.875 / (0.020 * 0.125))
    assert b["min_cost_over_gain"] > 1 and np.isclose(b["max_rebate_per_usdc_of_fee"], 0.375)
    # a wide clip with a narrow cap makes the manipulation pay: the bound must say so
    bad = asar.score_raising_cost_gain(cap=0.002, clip=0.05, bench_min=0.0, rho=0.25, beta=1.0, symmetric=False)
    assert bad["min_cost_over_gain"] < 1


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok  ", t.__name__)
    print(f"{len(tests)} tests passed")
