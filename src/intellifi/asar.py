"""ASAR, a counterfactual maker-rebate rule weighted by counterparty win rate: allocation, exit candidates,
wash-attack model.

The rule re-splits the maker rebate pool by ``weight = (alpha + beta * CPWinRate) * volume``, where
a maker's CPWinRate is the USDC-weighted share of the flow trading against it that ends on the winning
side. The functions below implement the rule's reference arithmetic on a per-maker table, so the same code
evaluates the rule

* when every tape row is read as a maker fill, and
* under the tape's verified conventions (who the maker is, whose side ``side`` is),

and they add the diagnostics that say what CPWinRate measures. Everything here is a pure transform of a
per-wallet table; the tape pass that builds the table is ``scripts/58_asar_extract.py``.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

GROUP_LABELS = ["Low-CP (HFT/flow makers)", "Mid-CP", "High-CP (core MM)"]


def _terciles(values: pd.Series, labels: list[str]) -> pd.Series:
    """Rank-based terciles of the reference arithmetic (ties broken by row order)."""
    order = values.rank(method="first")
    n = len(values)
    return pd.cut(order, [0, n / 3, 2 * n / 3, n + 1], labels=labels)


def allocate(g: pd.DataFrame, pool: float, alpha: float = 0.0, beta: float = 1.0) -> pd.DataFrame:
    """Add CPWinRate and every allocation the rule is compared with. ``g`` is indexed by wallet with
    ``n_fills, volume_usdc, scored_usdc, taker_win_usdc``; rows are sorted by wallet (the reference
    groupby order) so rank ties resolve identically."""
    g = g.sort_index().copy()
    g["cp_winrate"] = np.where(g["scored_usdc"] > 0, g["taker_win_usdc"] / g["scored_usdc"], np.nan)
    scored = g["cp_winrate"].notna()
    sv = g.loc[scored, "volume_usdc"].sum()
    g["old_rebate"] = pool / len(g)                                         # equal split, all makers
    g["old_rebate_pro"] = np.where(scored, pool * g["volume_usdc"] / sv, 0.0)  # pro-rata by volume
    g["new_rebate"] = pool * g["cp_winrate"] / g.loc[scored, "cp_winrate"].sum()   # pure CPWinRate
    w = np.where(scored, (alpha + beta * g["cp_winrate"].fillna(0)) * g["volume_usdc"], 0.0)
    g["new_rebate_vw"] = pool * w / w.sum()                                 # (alpha + beta*CP) x volume
    g["delta"] = g["new_rebate"] - g["old_rebate"]
    g["delta_vw"] = g["new_rebate_vw"] - g["old_rebate"]
    g["delta_vw_pro"] = g["new_rebate_vw"] - g["old_rebate_pro"]
    return g


def group_table(g: pd.DataFrame, pool: float, min_usdc: float = 10.0,
                extra: dict[str, str] | None = None) -> pd.DataFrame:
    """Share of the pool by CPWinRate tercile among eligible makers (the stage-2 table).
    ``extra`` maps an output column to another per-maker rebate column to report alongside."""
    elig = g[(g["volume_usdc"] >= min_usdc) & g["cp_winrate"].notna()].copy()
    elig["group"] = _terciles(elig["cp_winrate"], GROUP_LABELS)
    cols = {"old_share": "old_rebate", "pro_share": "old_rebate_pro", "new_share": "new_rebate",
            "new_vw_share": "new_rebate_vw", **(extra or {})}
    agg = {"n_makers": ("old_rebate", "size"), "cp_winrate": ("cp_winrate", "mean"),
           "volume_share": ("volume_usdc", "sum")}
    agg.update({k: (v, "sum") for k, v in cols.items()})
    t = elig.groupby("group", observed=True).agg(**agg)
    t["volume_share"] = t["volume_share"] / g["volume_usdc"].sum() * 100
    for k in cols:
        t[k] = t[k] / pool * 100
    return t


def exit_candidates(g: pd.DataFrame, h1: pd.Series, h2: pd.Series, min_h1: float = 500.0,
                    drop: float = 0.1) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Mid-tier (P50-P95 of scored makers' volume) makers active in the first half of the window
    (>= ``min_h1`` USDC) and below ``drop`` of that in the second half; their rebates under each rule."""
    scored = g[g["cp_winrate"].notna()]
    p50, p95 = scored["volume_usdc"].quantile([0.50, 0.95])
    mid = scored[(scored["volume_usdc"] >= p50) & (scored["volume_usdc"] <= p95)]
    a = h1.reindex(mid.index).fillna(0.0)
    b = h2.reindex(mid.index).fillna(0.0)
    keep = (a >= min_h1) & (b < drop * a)
    cols = ["n_fills", "volume_usdc", "cp_winrate", "old_rebate", "old_rebate_pro", "new_rebate_vw",
            "delta_vw", "delta_vw_pro"]
    ex = mid.loc[keep, cols].copy()
    ex["h1_usdc"] = a[keep]
    ex["h2_usdc"] = b[keep]
    ex["rebate_x"] = ex["new_rebate_vw"] / ex["old_rebate"]
    ex["rebate_x_pro"] = ex["new_rebate_vw"] / ex["old_rebate_pro"]
    ok = mid["old_rebate_pro"] > 0
    sv = scored["volume_usdc"].sum()
    stats = {
        "p50": float(p50), "p95": float(p95), "n_mid": int(len(mid)), "n_exit": int(len(ex)),
        "uplift_pct_vs_prorata": float(((mid["new_rebate_vw"] - mid["old_rebate_pro"]) / mid["old_rebate_pro"])[ok].mean() * 100),
        "uplift_pct_vs_equal": float(((mid["new_rebate_vw"] - mid["old_rebate"]) / mid["old_rebate"]).mean() * 100),
        "breakeven_cp": float((scored["cp_winrate"] * scored["volume_usdc"]).sum() / sv),
    }
    split = pd.DataFrame()
    if len(ex):
        ec = ex[ex["old_rebate_pro"] > 0].copy()
        ec["cp_tercile"] = _terciles(ec["cp_winrate"], ["low CP", "mid CP", "high CP"])
        split = ec.groupby("cp_tercile", observed=True).agg(
            n_makers=("rebate_x_pro", "size"), mean_cp=("cp_winrate", "mean"),
            rebate_ratio_vs_prorata=("rebate_x_pro", "mean"))
        stats.update(avg_old_equal=float(ex["old_rebate"].mean()), avg_old_pro=float(ex["old_rebate_pro"].mean()),
                     avg_asar=float(ex["new_rebate_vw"].mean()), rebate_x_pro=float(ex["rebate_x_pro"].mean()))
    return ex, split, stats


def attack_model(g: pd.DataFrame, pool: float, fee_rate: float, sig_h: float) -> tuple[pd.DataFrame, dict]:
    """The reference wash-trade cost/benefit curves: benefit = pool*V/(W+V) - pool/N,
    capped at 2x the mean rebate per account; cost = fee_rate*V (+ sig_h*V under the time lock)."""
    scored = g[g["cp_winrate"].notna()]
    w = float((scored["cp_winrate"] * scored["volume_usdc"]).sum())
    n_all = len(g)
    cap = 2 * pool / len(scored)
    v = np.logspace(3, 7.5, 40)
    benefit_raw = pool * v / (w + v) - pool / n_all
    benefit = np.minimum(pool * v / (w + v), cap) - pool / n_all
    cost_lock = fee_rate * v + sig_h * v
    cost_nolock = fee_rate * v
    prof_lock = benefit - cost_lock
    prof_nolock = benefit_raw - cost_nolock
    prof_lock_only = benefit_raw - cost_lock
    prof_cap_only = benefit - cost_nolock
    atk = pd.DataFrame({"wash_volume": v, "benefit_uncapped": benefit_raw, "benefit_capped": benefit,
                        "cost_with_timelock": cost_lock, "cost_no_timelock": cost_nolock,
                        "profit_capped_timelock": prof_lock, "profit_uncapped_nolock": prof_nolock})
    stats = {
        "W": w, "N_all": n_all, "n_scored": int(len(scored)), "rebate_cap": float(cap), "sig_h": float(sig_h),
        "max_profit_no_defense": float(prof_nolock.max()), "max_profit_lock_only": float(prof_lock_only.max()),
        "max_profit_cap_only": float(prof_cap_only.max()), "max_profit_cap_lock": float(prof_lock.max()),
        "argmax_v_cap_lock": float(v[np.argmax(prof_lock)]),
        "be_no_defense": float(v[np.argmin(np.abs(benefit_raw - cost_nolock))]),
        "be_cap_lock": float(v[np.argmin(np.abs(benefit - cost_lock))]),
        "profit_cap_lock_at_1m": float(prof_lock[np.argmin(np.abs(v - 1e6))]),
        "profit_no_defense_at_1m": float(prof_nolock[np.argmin(np.abs(v - 1e6))]),
        # what drives the sign: rebate earned per washed dollar at CP = 1 vs cost per washed dollar
        "marginal_rebate_per_usdc": float(pool / w), "marginal_cost_fee_only": float(fee_rate),
        "marginal_cost_with_lock": float(fee_rate + sig_h), "outside_option_pool_over_n": float(pool / n_all),
        # profit of one account washing exactly up to the cap, WITHOUT the -pool/N constant
        "wash_volume_to_reach_cap": float(cap * w / (pool - cap)),
        "profit_at_cap_with_lock_before_constant": float(cap - (fee_rate + sig_h) * cap * w / (pool - cap)),
        "profit_at_cap_fee_only_before_constant": float(cap - fee_rate * cap * w / (pool - cap)),
    }
    return atk, stats


def wcorr(x: np.ndarray, y: np.ndarray, w: np.ndarray | None = None) -> float:
    """Pearson correlation, optionally weighted."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    if w is None:
        w = np.ones_like(x)
    w = np.asarray(w, float)
    m = np.isfinite(x) & np.isfinite(y) & np.isfinite(w) & (w > 0)
    x, y, w = x[m], y[m], w[m]
    if len(x) < 3:
        return float("nan")
    mx, my = np.average(x, weights=w), np.average(y, weights=w)
    cov = np.average((x - mx) * (y - my), weights=w)
    sx = np.sqrt(np.average((x - mx) ** 2, weights=w))
    sy = np.sqrt(np.average((y - my) ** 2, weights=w))
    return float(cov / (sx * sy)) if sx > 0 and sy > 0 else float("nan")


def price_confound(g: pd.DataFrame, min_scored: float = 1000.0) -> dict:
    """What CPWinRate measures. ``exp_cp`` is the CPWinRate a maker would have if every counterparty won
    exactly as often as the price it paid implies (zero adverse selection); ``loss_rate`` is the
    counterparties' realised gross profit against the maker per USDC traded (the adverse-selection
    transfer itself). A measure of adverse selection should track ``loss_rate`` and the excess over
    ``exp_cp``, not ``exp_cp``."""
    d = g[(g["scored_usdc"] >= min_scored) & g["cp_winrate"].notna()].copy()
    d["exp_cp"] = d["exp_tw_usdc"] / d["scored_usdc"]
    d["excess_cp"] = d["cp_winrate"] - d["exp_cp"]
    d["loss_rate"] = d["cp_pnl"] / d["scored_usdc"]
    v = d["volume_usdc"].to_numpy()
    out = {"n_makers": int(len(d)), "min_scored_usdc": min_scored,
           "volume_share_covered_pct": float(d["volume_usdc"].sum() / g["volume_usdc"].sum() * 100)}
    for nm, col in (("exp_cp", "exp_cp"), ("excess_cp", "excess_cp"), ("loss_rate", "loss_rate")):
        out[f"corr_cp_{nm}"] = wcorr(d["cp_winrate"], d[col])
        out[f"corr_cp_{nm}_volw"] = wcorr(d["cp_winrate"], d[col], v)
    out["r2_cp_on_exp_cp"] = out["corr_cp_exp_cp"] ** 2
    out["r2_cp_on_exp_cp_volw"] = out["corr_cp_exp_cp_volw"] ** 2
    # ASAR weight vs the weight a zero-adverse-selection market would give the same makers
    out["corr_asar_weight_vs_priceonly_weight"] = wcorr(d["cp_winrate"] * d["volume_usdc"], d["exp_cp"] * d["volume_usdc"])
    out["volw_mean_cp"] = float(np.average(d["cp_winrate"], weights=v))
    out["volw_mean_exp_cp"] = float(np.average(d["exp_cp"], weights=v))
    out["volw_mean_loss_rate"] = float(np.average(d["loss_rate"], weights=v))
    d["group"] = _terciles(d["cp_winrate"], ["low CP", "mid CP", "high CP"])
    t = d.groupby("group", observed=True).apply(lambda s: pd.Series({
        "n_makers": len(s), "volume_musd": s["volume_usdc"].sum() / 1e6,
        "cp": np.average(s["cp_winrate"], weights=s["scored_usdc"]),
        "cp_if_no_adverse_selection": np.average(s["exp_cp"], weights=s["scored_usdc"]),
        "excess_cp": np.average(s["excess_cp"], weights=s["scored_usdc"]),
        "counterparty_profit_per_100usd": s["cp_pnl"].sum() / s["scored_usdc"].sum() * 100,
        "share_of_makers_losing_pct": (s["cp_pnl"] > 0).mean() * 100}), include_groups=False)
    out["by_cp_tercile"] = t
    return out


# ---------------------------------------------------------------------------------------------------
# Repaired rule: a price-neutral, repeatable score applied as a bounded tilt of the fee-based rebate
# ---------------------------------------------------------------------------------------------------

def split_reliability(df: pd.DataFrame, a: str, b: str, scores: dict[str, tuple[str, str, float]],
                      mask: pd.Series) -> dict:
    """Agreement of each per-maker score between two disjoint samples ``a`` and ``b`` (column suffixes).
    ``scores`` maps a name to (numerator column, denominator column, sign). A score that measures a
    property of the maker repeats; a score that is mostly outcome noise does not."""
    q = df[mask]
    out = {"n_makers": int(len(q))}
    for name, (num, den, sign) in scores.items():
        x = sign * q[f"{num}_{a}"] / q[f"{den}_{a}"]
        y = sign * q[f"{num}_{b}"] / q[f"{den}_{b}"]
        ok = np.isfinite(x) & np.isfinite(y)
        out[name] = {"pearson": float(x[ok].corr(y[ok])), "spearman": float(x[ok].corr(y[ok], method="spearman")),
                     "n": int(ok.sum())}
    return out


def relative_adverse_cells(cells: pd.DataFrame, num: str = "num", den: str = "den",
                           keys: tuple[str, ...] = ("pbin", "fr")) -> pd.DataFrame:
    """Benchmark each maker's clipped adverse move against the platform at the same price.

    ``cells`` has one row per maker and cell (``wallet``, ``*keys``, and possibly a sample split), with
    ``num`` = weighted sum of the clipped adverse move and ``den`` = sum of weights. Clipping a skewed
    move biases its mean by price level, so the raw clipped average is not price-neutral. This adds

    * ``bench``  the leave-one-out platform mean of ``num / den`` in the cell: every other maker's fills
      at that price, never the maker's own (a large maker would otherwise be compared with itself);
    * ``excess`` ``num - bench * den``, the maker's adverse move beyond what any maker gets at that price.

    A maker's relative score over any set of rows is ``sum(excess) / sum(den)`` on the rows with a
    benchmark; it averages zero in every cell by construction."""
    c = cells.copy()
    tot = c.groupby(list(keys), observed=True)[[num, den]].transform("sum")
    own = c.groupby(["wallet", *keys], observed=True)[[num, den]].transform("sum")
    d = tot[den] - own[den]
    c["bench"] = ((tot[num] - own[num]) / d).where(d > 0)
    c["excess"] = c[num] - c["bench"] * c[den]
    return c


def markout_multiplier(adv: pd.Series, n: pd.Series, adv_cap: float, beta: float = 1.0,
                       k: float = 1000.0, symmetric: bool = False) -> pd.Series:
    """Rebate multiplier. ``adv`` is the maker's average adverse price move per share after its fills
    (positive = the price moved against the maker).

    One-sided (default): in [1, 1 + beta]; 1 when the maker is not picked off, rising linearly to
    1 + beta at ``adv_cap``. Symmetric: in [1 - beta, 1 + beta], linear in ``adv`` between -cap and +cap,
    so a maker cannot gain by splitting its favourable and adverse fills across accounts (the one-sided
    floor makes the rule convex, and a convex rule pays for that split). Either way the tilt is shrunk
    toward 1 by n / (n + k) when the score rests on few matched fills."""
    lo = -adv_cap if symmetric else 0.0
    s = (adv.clip(lower=lo, upper=adv_cap) / adv_cap).fillna(0.0)
    lam = (n / (n + k)).fillna(0.0)
    return 1.0 + beta * s * lam


def score_raising_cost_gain(cap: float, clip: float, bench_min: float, rho: float, beta: float,
                            norm: float = 1.0, symmetric: bool = True, grid: int = 201) -> dict:
    """Self-matched fills used to raise one's own score: cost over gain, minimised over where the maker
    ends up in the band. To lift a fee-weighted score to ``s`` a maker needs washed fees
    ``F_w = F_l * ds / (c_eff - s)`` per legitimate fee ``F_l`` (each washed fill contributes at most
    ``c_eff = clip - bench_min``), pays ``F_w * (1 - rate(s))`` net of the rebate on those fills, and
    gains ``rho * beta * ds / cap / norm * F_l`` on its legitimate fees. The ratio does not depend on
    ``ds``; a value above 1 means the manipulation loses money everywhere in the band. Costs are a
    lower bound: every washed fill is assumed to reach the clip."""
    c_eff = clip - bench_min
    s = np.linspace(-cap if symmetric else 0.0, cap, grid)
    rate = rho * (1.0 + beta * s / cap) / norm
    ratio = cap * (1.0 - rate) / ((c_eff - s) * rho * beta / norm)
    i = int(np.argmin(ratio))
    return {"c_eff": float(c_eff), "min_cost_over_gain": float(ratio[i]), "at_score": float(s[i]),
            "max_rebate_per_usdc_of_fee": float(rate.max())}


def allocate_tilted(base: pd.Series, mult: pd.Series, pool: float) -> pd.Series:
    """Split ``pool`` in proportion to base x multiplier (base = the maker's fee-based rebate today)."""
    w = base.fillna(0.0) * mult
    return pool * w / w.sum()


def followup_by_score(q: pd.DataFrame, score: pd.Series, outcomes: dict[str, tuple[str, str, float]],
                      n_groups: int = 5) -> dict:
    """Rank makers by ``score`` (measured on one sample) and report pooled outcomes on another sample for
    the bottom and top group; each outcome is sign * sum(numerator) / sum(denominator)."""
    grp = pd.qcut(score.rank(method="first"), n_groups, labels=False)
    out = {}
    for name, (num, den, sign) in outcomes.items():
        rate = sign * q[num] / q[den]
        ok = np.isfinite(rate) & np.isfinite(score)
        lo, hi = q[grp == 0], q[grp == n_groups - 1]
        out[name] = {"spearman": float(score[ok].corr(rate[ok], method="spearman")),
                     "bottom_group": float(sign * lo[num].sum() / lo[den].sum()),
                     "top_group": float(sign * hi[num].sum() / hi[den].sum())}
    return out
