#!/usr/bin/env python
"""ASAR counterfactual-rebate study, step 2: assemble the stores from scripts/58 and run the model.

Runs the rule's three stages (rebate reallocation, exit candidates and repair scenarios, wash-trade
cost/benefit) on the full v2 tape under two readings of the tape:

  all_rows   every row's `maker` field read as a liquidity provider and `side` as the counterparty's
             side (kept to show how much the tape's row convention matters at full scale);
  corrected  the tape's verified conventions: makers are the owners of `is_taker_order = FALSE` rows,
             `side` is their own side, so CPWinRate = 1 - (owner-win volume / scored volume).

It then adds further checks: reconciliation against the committed platform totals,
whether CPWinRate tracks adverse selection or the price level, whether it persists, who receives the
reallocated pool, and the wash-trade economics under the fee schedule actually charged.

Writes data/export/asar_rq3/{corrected,all_rows}/ (tables, figures, summaries) and docs/asar_rq3.json.

  systemd-run --user --scope -p MemoryMax=6G -p MemorySwapMax=0 .venv/bin/python scripts/59_asar_model.py
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import duckdb                                   # noqa: E402
import matplotlib                               # noqa: E402
matplotlib.use("Agg")
import matplotlib.pyplot as plt                 # noqa: E402
from intellifi import asar                      # noqa: E402
from intellifi import config as _cfg            # noqa: E402

REG = _cfg.PARQUET_DIR / "ctf_v2_conditions.parquet"
ELASTS = [0.1, 0.25, 0.5]
SMALL_SAMPLE_FIT = {"slope": -0.0065, "intercept": 0.202, "r": -0.03, "n": 28933,
             "source": "small-sample estimate (RQ1 sample x Gamma volume_clob), carried over"}


# ------------------------------------------------------------------ assembly
def load_wallets(con, s: Path) -> pd.DataFrame:
    def m(c):  # maker-row sum
        return f"sum(CASE WHEN NOT is_tk THEN {c} END)"

    def t(c):  # taker-record sum
        return f"sum(CASE WHEN is_tk THEN {c} END)"
    return con.sql(f"""
        SELECT wallet, {m('n')} m_n, {m('usdc')} m_usdc, {m('scored_usdc')} m_scored, {m('own_win_usdc')} m_own_win,
               {m('exp_own_usdc')} m_exp_own, {m('own_pnl')} m_own_pnl, {m('fee_equiv')} m_fee_equiv,
               {m('rebate_model')} m_rebate_model, {m('pq_unmapped')} m_pq_unmapped,
               {t('n')} t_n, {t('usdc')} t_usdc, {t('scored_usdc')} t_scored, {t('own_win_usdc')} t_own_win,
               {t('fee_paid')} t_fee_paid
        FROM read_parquet('{(s / 's1_wallet' / '*.parquet').as_posix()}') GROUP BY 1""").df().set_index("wallet").fillna(0.0)


def load_halves(con, s: Path, mid_day: int, last_day: int) -> pd.DataFrame:
    def mh(c, cond):
        return f"sum(CASE WHEN NOT is_tk AND {cond} THEN {c} END)"
    h1, h2 = f"day_idx <= {mid_day}", f"day_idx > {mid_day}"
    cols = ", ".join(f"{mh(c, h1)} m_{c}_h1, {mh(c, h2)} m_{c}_h2"
                     for c in ("usdc", "scored_usdc", "own_win_usdc", "exp_own_usdc", "own_pnl"))
    return con.sql(f"""
        SELECT wallet, {cols},
               sum(CASE WHEN {h1} THEN usdc END) a_usdc_h1, sum(CASE WHEN {h2} THEN usdc END) a_usdc_h2,
               min(CASE WHEN NOT is_tk THEN day_idx END) m_first_day, max(CASE WHEN NOT is_tk THEN day_idx END) m_last_day,
               count(DISTINCT CASE WHEN NOT is_tk THEN day_idx END) m_days,
               sum(CASE WHEN NOT is_tk AND day_idx > {last_day - 60} THEN usdc END) m_last60,
               sum(CASE WHEN NOT is_tk AND day_idx <= {last_day - 60} THEN usdc END) m_pre60
        FROM read_parquet('{(s / 's2_walletday' / '*.parquet').as_posix()}') GROUP BY 1""").df().set_index("wallet")


def hourly_moves(con, s: Path) -> dict:
    con.execute(f"""CREATE OR REPLACE TEMP TABLE th AS
        SELECT tok, hr, arg_max(last_price, k) price, sum(tk_usdc) tk_usdc
        FROM read_parquet('{(s / 's3_tokhour' / '*.parquet').as_posix()}') GROUP BY 1, 2""")
    r = con.sql("""
        WITH x AS (SELECT price, lag(price) OVER (PARTITION BY tok ORDER BY hr) prev FROM th)
        SELECT count(*) n, median(abs(price / prev - 1)) med_rel, quantile_cont(abs(price / prev - 1), 0.25) q25_rel,
               quantile_cont(abs(price / prev - 1), 0.75) q75_rel, avg((price = prev)::INT) share_zero,
               median(abs(price - prev)) med_abs_pp
        FROM x WHERE prev IS NOT NULL AND prev > 0""").fetchone()
    n_th, n_tok = con.sql("SELECT count(*), count(DISTINCT tok) FROM th").fetchone()
    return {"n_token_hours": int(n_th), "n_tokens": int(n_tok), "n_returns": int(r[0]), "median_abs_rel": float(r[1]),
            "q25_abs_rel": float(r[2]), "q75_abs_rel": float(r[3]), "share_zero_move": float(r[4]),
            "median_abs_price_change": float(r[5])}


def error_liquidity_fit(con) -> dict:
    """Re-estimate the error-liquidity slope on this repo's verified series: absolute
    forecast error one day before resolution (price_series_rq1, fee era) on log10 of the market's
    taker USDC volume from the tape. Requires the `th` table from hourly_moves()."""
    ps = _cfg.DATA_DIR / "export" / "price_series_rq1.parquet"
    if not ps.exists():
        return {}
    d = con.sql(f"""
        WITH tv AS (SELECT tok, sum(tk_usdc) v FROM th GROUP BY 1),
             rt AS (SELECT hash(token0) tok, lower(condition_id) cid FROM read_parquet('{REG.as_posix()}') WHERE token0 IS NOT NULL
                    UNION ALL
                    SELECT hash(token1), lower(condition_id) FROM read_parquet('{REG.as_posix()}') WHERE token1 IS NOT NULL),
             cv AS (SELECT cid, sum(v) vol FROM tv JOIN rt USING (tok) GROUP BY 1)
        SELECT abs(p.p_1d - p.realized_y0) abs_err, cv.vol
        FROM read_parquet('{ps.as_posix()}') p JOIN cv ON cv.cid = lower(p.condition_id)
        WHERE p.era = 'v2' AND p.p_1d IS NOT NULL AND p.realized_y0 IS NOT NULL AND cv.vol > 0""").df()
    if len(d) < 1000:
        return {}
    lg = np.log10(d["vol"].to_numpy())
    b, a = np.polyfit(lg, d["abs_err"].to_numpy(), 1)
    r = float(np.corrcoef(lg, d["abs_err"].to_numpy())[0, 1])
    return {"slope": float(b), "intercept": float(a), "r": r, "r2": r * r, "n": int(len(d)),
            "source": "this repo: |p_1d - outcome| (price_series_rq1, fee era) on log10 tape taker USDC volume"}


# ------------------------------------------------------------------ figures
def fig_groups(grp: pd.DataFrame, pool: float, title: str, path: Path, extra: dict | None = None) -> None:
    series = [("old_share", "Old (equal split)", "#8a93a6"), ("pro_share", "Old (pro-rata volume)", "#e08a2e"),
              ("new_share", "ASAR (CPWinRate)", "#2f5cff"), ("new_vw_share", "ASAR (CPWinRate x volume)", "#0e8a5f")]
    for k, (lab, col) in (extra or {}).items():
        series.insert(2, (k, lab, col))
    fig, ax = plt.subplots(figsize=(10, 4.8))
    x = np.arange(len(grp))
    w = 0.8 / len(series)
    for j, (k, lab, col) in enumerate(series):
        xs = x - 0.4 + w / 2 + j * w
        ax.bar(xs, grp[k], w * 0.94, label=lab, color=col)
        for xi, v in zip(xs, grp[k]):
            ax.text(xi, v, f"{v:.1f}", ha="center", va="bottom", fontsize=7)
    ax.set_xticks(x, [str(t).replace(" (", "\n(") for t in grp.index])
    ax.set_ylabel("share of rebate pool (%)")
    ax.set_title(title)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def fig_exit(st: dict, title: str, path: Path) -> None:
    fig, ax = plt.subplots(figsize=(8, 4.8))
    if st.get("n_exit"):
        vals = [st["avg_old_equal"], st["avg_old_pro"], st["avg_asar"]]
        ax.bar(["old (equal split)", "old (pro-rata volume)", "ASAR (CP x volume)"], vals,
               color=["#8a93a6", "#e08a2e", "#0e8a5f"], width=0.55)
        for i, v in enumerate(vals):
            ax.text(i, v, f"${v:,.0f}", ha="center", va="bottom")
        ax.set_ylabel("avg rebate per exiting maker (USDC)")
    ax.set_title(title)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def fig_repair(slope: float, title: str, path: Path) -> None:
    ys = np.linspace(1, 100, 50)
    fig, ax = plt.subplots(figsize=(8, 4.8))
    for e in ELASTS:
        ax.plot(ys, -slope * np.log10(1 + ys * e / 100) * 100, label=f"elasticity {e}")
    ax.set_xlabel("HYPOTHETICAL profit uplift of mid-tier makers (%)")
    ax.set_ylabel("calibration error reduction (pp)")
    ax.set_title(title)
    ax.grid(alpha=0.3)
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def fig_attack(atk: pd.DataFrame, st: dict, title: str, path: Path) -> None:
    fig, ax = plt.subplots(figsize=(8, 5))
    v = atk["wash_volume"]
    ax.plot(v, atk["benefit_uncapped"].clip(lower=1e-2), label="benefit uncapped", lw=1.5, color="#2f5cff", alpha=0.7)
    ax.plot(v, atk["benefit_capped"].clip(lower=1e-2), label="benefit with per-account cap", lw=2, color="#2f5cff")
    ax.plot(v, atk["cost_with_timelock"], label="cost WITH 1h time lock (fee + inventory)", color="#c0392b", lw=2)
    ax.plot(v, atk["cost_no_timelock"], "--", label="cost WITHOUT time lock (fee only)", color="#e08a2e", lw=1.5)
    ax.set_xscale("log")
    ax.set_yscale("log")
    ax.set_xlabel("wash-trading volume (USDC)")
    ax.set_ylabel("USDC")
    ax.set_title(title)
    ax.axvline(st["be_cap_lock"], color="#c0392b", ls=":", alpha=0.6)
    ax.grid(alpha=0.3, which="both")
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def fit_re_line(f: dict | None) -> str:
    if not f:
        return "re-estimate on this repo's series: not available"
    return (f"{f['source']}, n={f['n']:,}:\n        abs_err = {f['intercept']:.3f} {f['slope']:+.4f} * log10(volume), "
            f"r = {f['r']:.3f}  ({f['slope'] * 0.301 * 100:+.2f} pp per doubling)")


# ------------------------------------------------------------------ one variant = the three stages
def run_variant(name: str, g0: pd.DataFrame, pool: float, fee_rate: float, h1: pd.Series, h2: pd.Series,
                sig_h: float, fit: dict, span_days: float, outdir: Path, scope: str,
                extra_rebates: dict | None = None, h1_alt: pd.Series | None = None,
                h2_alt: pd.Series | None = None) -> dict:
    outdir.mkdir(parents=True, exist_ok=True)
    g = asar.allocate(g0, pool)
    extra_cols, extra_fig = {}, {}
    for k, (col, lab, colr) in (extra_rebates or {}).items():
        g[col] = pool * g0[col].reindex(g.index).fillna(0.0) / g0[col].sum()
        extra_cols[k] = col
        extra_fig[k] = (lab, colr)
    grp = asar.group_table(g, pool, extra=extra_cols)
    scored = g[g["cp_winrate"].notna()]
    elig = g[(g["volume_usdc"] >= 10.0) & g["cp_winrate"].notna()]
    hi = asar._terciles(elig["cp_winrate"], asar.GROUP_LABELS) == asar.GROUP_LABELS[2]
    moved, moved_vw = float(elig.loc[hi, "delta"].sum()), float(elig.loc[hi, "delta_vw"].sum())
    moved_vw_pro = float(elig.loc[hi, "delta_vw_pro"].sum())
    net_transfer_vs_pro = float(g["delta_vw_pro"].clip(lower=0).sum() / pool * 100)

    ex, split, st3 = asar.exit_candidates(g, h1, h2)
    st3_alt = None
    if h1_alt is not None:
        _, split_alt, st3_alt = asar.exit_candidates(g, h1_alt, h2_alt)
        st3_alt["split"] = split_alt.round(3).reset_index().to_dict("records")
    atk, st4 = asar.attack_model(g, pool, fee_rate, sig_h)

    g.reset_index().round(4).to_csv(outdir / "asar_full_results.csv", index=False)
    ex.sort_values("h1_usdc", ascending=False).round(2).to_csv(outdir / "exiting_makers.csv")
    atk.round(2).to_csv(outdir / "attack_breakeven.csv", index=False)
    fig_groups(grp, pool, f"ASAR counterfactual, full v2 tape, {name} (pool={pool:,.0f} USDC)",
               outdir / "asar_rebate_comparison.png", extra_fig)
    fig_exit(st3, f"Stage 3.2: {st3['n_exit']:,} declining mid-tier makers ({name})", outdir / "figC_midtier_gain.png")
    fig_repair(fit["slope"], "Stage 3.4: liquidity uplift -> calibration repair", outdir / "figD_error_repair.png")
    fig_attack(atk, st4, f"Stage 4: wash-trade attack cost vs benefit ({name})", outdir / "figE_attack_costbenefit.png")

    top = g.nlargest(5, "delta_vw_pro")[["n_fills", "volume_usdc", "cp_winrate", "old_rebate_pro", "new_rebate_vw", "delta_vw_pro"]]
    s2 = f"""ASAR RQ3 stage 2 results (FULL v2 tape, {span_days:.0f} days) - {name}
================================================================
Scope: {scope}
Pool = {fee_rate:.0%} x volume = {pool:,.0f} USDC (nominal flat fee; shares are invariant to it)
Makers {len(g):,}; scored {len(scored):,}; eligible (>= $10, scored) {len(elig):,}
Scored volume {scored['scored_usdc'].sum():,.0f} of {g['volume_usdc'].sum():,.0f} USDC ({scored['scored_usdc'].sum() / g['volume_usdc'].sum() * 100:.1f}%)

Rebate share by CPWinRate tercile (% of pool, eligible makers):
{grp.round(2).to_string()}

Net rebate moved to the High-CP tercile:
  pure CPWinRate vs equal split : {moved:+,.0f} USDC ({moved / pool * 100:+.1f}% of pool)
  CP x volume vs equal split    : {moved_vw:+,.0f} USDC ({moved_vw / pool * 100:+.1f}% of pool)
  CP x volume vs pro-rata       : {moved_vw_pro:+,.0f} USDC ({moved_vw_pro / pool * 100:+.1f}% of pool)
Net transfer between makers, CP x volume vs pro-rata: {net_transfer_vs_pro:.1f}% of pool

Top 5 gainers (CP x volume vs pro-rata):
{top.round(2).to_string()}
"""
    (outdir / "asar_stage2_summary.txt").write_text(s2)
    s34 = f"""ASAR RQ3 stages 3+4 results (FULL v2 tape, {span_days:.0f} days) - {name}
================================================================
Scope: {scope}
Pool = {fee_rate:.0%} x volume = {pool:,.0f} USDC; scored makers {len(scored):,}/{len(g):,}

STAGE 3 - MACRO IMPLICATIONS
  3.1 exit candidates: mid-tier scored makers (volume P50-P95 = ${st3['p50']:,.0f}-${st3['p95']:,.0f}; {st3['n_mid']:,} makers),
      active in the first half of the tape (>= $500) but <10% of that in the second half: {st3['n_exit']:,} makers.
  3.2 avg rebate for these makers:
      equal-split baseline  ${st3.get('avg_old_equal', float('nan')):,.2f}
      pro-rata baseline     ${st3.get('avg_old_pro', float('nan')):,.2f}
      ASAR (CP x volume)    ${st3.get('avg_asar', float('nan')):,.2f}   (x{st3.get('rebate_x_pro', float('nan')):.2f} vs pro-rata)
      Break-even CP (volume-weighted avg) = {st3['breakeven_cp']:.3f}
      Split by CP tercile (rebate ratio vs pro-rata equals CP / break-even CP by construction):
{split.round(2).to_string()}
  3.3 mid-tier avg rebate change under ASAR: {st3['uplift_pct_vs_prorata']:+.0f}% vs pro-rata ({st3['uplift_pct_vs_equal']:+.0f}% vs equal split).
  3.4 error-liquidity slope, cross-section (not causal):
      {fit['source']}, n={fit['n']:,}:
        abs_err = {fit['intercept']:.3f} {fit['slope']:+.4f} * log10(volume), r = {fit['r']:.3f}  ({fit['slope'] * 0.301 * 100:+.2f} pp per doubling)
      {fit_re_line(fit.get('re'))}

STAGE 4 - SECURITY (reference wash-trade model)
  Costs: taker fee {fee_rate:.0%} x V + inventory risk sigma_1h x V (median hourly move {st4['sig_h']:.4f}).
  Benefit: pool * V / (W + V) - pool / N, W = {st4['W']:,.0f}, capped at {st4['rebate_cap']:,.0f} USDC per account.
  Rebate earned per washed USDC at CP=1: {st4['marginal_rebate_per_usdc']:.4f}; cost per washed USDC: fee {st4['marginal_cost_fee_only']:.4f}, fee+lock {st4['marginal_cost_with_lock']:.4f}
  Max attack profit by defense combo:
      no defense (fee only) : ${st4['max_profit_no_defense']:+,.0f}
      time lock alone       : ${st4['max_profit_lock_only']:+,.0f}
      cap alone             : ${st4['max_profit_cap_only']:+,.0f}
      cap + time lock       : ${st4['max_profit_cap_lock']:+,.2f}
  (the constant -pool/N = -${st4['outside_option_pool_over_n']:,.0f} is subtracted from every benefit)
"""
    (outdir / "asar_stage34_summary.txt").write_text(s34)
    return {"pool": pool, "n_makers": int(len(g)), "n_scored": int(len(scored)), "n_eligible": int(len(elig)),
            "volume_usdc": float(g["volume_usdc"].sum()), "scored_usdc": float(scored["scored_usdc"].sum()),
            "group_table": grp.round(3).reset_index().astype({"group": str}).to_dict("records"),
            "moved_to_high_cp_pure": moved, "moved_to_high_cp_vw": moved_vw, "moved_to_high_cp_vw_vs_prorata": moved_vw_pro,
            "net_transfer_vs_prorata_pct_of_pool": net_transfer_vs_pro,
            "stage3": {**st3, "split": split.round(3).reset_index().astype({"cp_tercile": str}).to_dict("records")},
            "stage3_exit_last60d": st3_alt, "stage4": st4, "_table": g}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stores", default=str(_cfg.PARQUET_DIR / "asar"))
    ap.add_argument("--out", default=str(_cfg.DATA_DIR / "export" / "asar_rq3"))
    ap.add_argument("--json", default=str(REPO / "docs" / "asar_rq3.json"))
    ap.add_argument("--fee-rate", type=float, default=0.02, help="nominal flat fee of the reference model")
    ap.add_argument("--memory-limit", default="3GB")
    ap.add_argument("--threads", type=int, default=4)
    args = ap.parse_args()
    s, out = Path(args.stores), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    work = s / "_work" / "spill59"
    work.mkdir(parents=True, exist_ok=True)

    con = duckdb.connect()
    con.execute(f"PRAGMA memory_limit='{args.memory_limit}'")
    con.execute(f"SET threads={args.threads}")
    con.execute("SET preserve_insertion_order=false")
    con.execute(f"SET temp_directory='{work.as_posix()}'")
    con.execute("SET max_temp_directory_size='30GB'")

    rep: dict = {"scope": "v2 tape, exchanges v2_a/v2_b, OrderFilled, deduped by (tx_hash, evt_index); "
                          "price in (0,1), shares > 0; outcomes from the on-chain CTF registry"}

    # ---- totals, reconciliation against the committed platform figures
    tot = con.sql(f"SELECT * FROM read_parquet('{(s / 's4_totals' / '*.parquet').as_posix()}')").df()
    files = con.sql(f"""SELECT sum(r) raw, sum(d) dedup FROM (SELECT filename, any_value(raw_rows_in_range) r, any_value(dedup_rows_in_range) d
                        FROM read_parquet('{(s / 's4_totals' / '*.parquet').as_posix()}', filename=true) GROUP BY 1)""").fetchone()
    raw_rows, dedup_rows = int(files[0]), int(files[1])
    okm = tot[tot["ok"] & ~tot["is_tk"]]
    okt = tot[tot["ok"] & tot["is_tk"]]
    ep0, ep1 = float(tot["ep_min"].min()), float(tot["ep_max"].max())
    span_days = (ep1 - ep0) / 86400
    mid_day, last_day = int(np.floor((ep0 + (ep1 - ep0) / 2) / 86400)), int(np.floor(ep1 / 86400))
    v2p = json.loads((REPO / "docs" / "v2_platform.json").read_text())
    taker_gross = float(-okm.loc[okm["scored"], "own_pnl"].sum())
    fee_scored = float(okt.loc[okt["scored"], "fee"].sum())
    rep["reconciliation"] = {
        "raw_rows": raw_rows, "dedup_rows": dedup_rows, "duplicate_rows_removed": raw_rows - dedup_rows,
        "duplicate_pct": (raw_rows - dedup_rows) / raw_rows * 100,
        "rows_failing_price_filter": int(tot.loc[~tot["ok"], "n"].sum()),
        "maker_rows": int(okm["n"].sum()), "taker_order_records": int(okt["n"].sum()),
        "taker_order_records_pct_of_rows": float(okt["n"].sum() / (okm["n"].sum() + okt["n"].sum()) * 100),
        "scored_maker_rows": int(okm.loc[okm["scored"], "n"].sum()),
        "scored_maker_rows_committed": v2p["n_linked_maker_fills"],
        "scored_taker_records": int(okt.loc[okt["scored"], "n"].sum()),
        "scored_taker_records_committed": v2p["n_linked_taker_orders"],
        "taker_gross_pnl": taker_gross, "taker_gross_pnl_committed": v2p["aggregate_taker_pnl"]["gross_pnl_usdc"],
        "taker_fees_scored": fee_scored, "taker_fees_committed": v2p["aggregate_taker_pnl"]["total_taker_fee_usdc"],
        "taker_fees_all": float(okt["fee"].sum()),
        "maker_row_usdc": float(okm["usdc"].sum()), "taker_notional_usdc": float(okt["usdc"].sum()),
        "self_match_maker_rows": int(okm.loc[okm["self_row"], "n"].sum()),
        "self_match_maker_usdc": float(okm.loc[okm["self_row"], "usdc"].sum()),
        "modeled_fee_equiv_maker_rows": float(okm["fee_equiv"].sum()),
        "modeled_fee_equiv_over_actual_fees": float(okm["fee_equiv"].sum() / okt["fee"].sum()),
        "tape_start": pd.to_datetime(ep0, unit="s", utc=True).isoformat(),
        "tape_end": pd.to_datetime(ep1, unit="s", utc=True).isoformat(), "span_days": span_days,
        "side_values": sorted(tot["side"].dropna().unique().tolist()),
    }
    lab = okm.groupby("lab")["usdc"].sum()
    rep["label_based_outcome_map"] = {
        "note": "reading outcomes from the CLOB label marks a token as a winner only when the label is 'yes'/'no'; "
                "any other label (up/down, over/under, team names) would be a loser on BOTH tokens, "
                "and negRisk tokens are absent from the CLOB token map",
        "maker_row_usdc_pct_by_clob_label": (lab / lab.sum() * 100).round(2).to_dict()}
    scored_share = okm.loc[okm["scored"], "usdc"].sum() / okm["usdc"].sum() * 100
    rep["scored_share_of_maker_volume_pct"] = float(scored_share)
    print(json.dumps(rep["reconciliation"], indent=1), flush=True)

    # ---- per-wallet tables
    w = load_wallets(con, s)
    hv = load_halves(con, s, mid_day, last_day).reindex(w.index)
    moves = hourly_moves(con, s)
    fit_own = error_liquidity_fit(con)
    sig_h = float(max(moves["median_abs_rel"], 0.001))
    rep["hourly_moves"] = moves
    rep["error_liquidity_fit"] = {"small_sample": SMALL_SAMPLE_FIT, "re_estimated": fit_own}
    fit = {**SMALL_SAMPLE_FIT, "re": fit_own}
    print(f"wallets {len(w):,}; sigma_1h {sig_h:.4f}; fit {fit}", flush=True)

    mk = w[w["m_n"] > 0]
    g_c = pd.DataFrame({"n_fills": mk["m_n"], "volume_usdc": mk["m_usdc"], "scored_usdc": mk["m_scored"],
                        "taker_win_usdc": mk["m_scored"] - mk["m_own_win"],
                        "exp_tw_usdc": mk["m_scored"] - mk["m_exp_own"], "cp_pnl": -mk["m_own_pnl"],
                        "fee_equiv": mk["m_fee_equiv"], "actual_rule_weight": mk["m_rebate_model"]})
    g_a = pd.DataFrame({"n_fills": w["m_n"] + w["t_n"], "volume_usdc": w["m_usdc"] + w["t_usdc"],
                        "scored_usdc": w["m_scored"] + w["t_scored"],
                        "taker_win_usdc": w["m_own_win"] + w["t_own_win"]})
    pool_c = args.fee_rate * float(okt["usdc"].sum())                    # nominal 2% of taker notional
    pool_a = args.fee_rate * float(tot.loc[tot["ok"], "usdc"].sum())     # every row summed
    real_fees = float(okt["fee"].sum())
    blended_rho = float(mk["m_rebate_model"].sum() / mk["m_fee_equiv"].sum())
    real_pool = real_fees * blended_rho          # rebate share of the fees actually charged
    rep["pools"] = {"nominal_corrected": pool_c, "nominal_all_rows": pool_a, "actual_taker_fees": real_fees,
                    "blended_rebate_share_rho": blended_rho, "rebate_pool_actual_fees_x_rho": real_pool,
                    "actual_fee_rate_on_taker_notional_pct": real_fees / float(okt["usdc"].sum()) * 100,
                    "nominal_pool_over_rebate_pool": pool_c / real_pool,
                    "note": "category fee map reproduces crypto fees exactly but overstates the other categories "
                            "(see modeled_fee_equiv_over_actual_fees), so the pool is anchored on fees charged"}
    # the same flow's win rate, weighted by the aggressor's cash vs by the maker's cash leg
    rep["flow_win_rate"] = {
        "aggressor_win_rate_weighted_by_aggressor_cash": float(w["t_own_win"].sum() / w["t_scored"].sum()),
        "aggressor_win_rate_weighted_by_maker_cash": float((mk["m_scored"] - mk["m_own_win"]).sum() / mk["m_scored"].sum()),
        "note": "CPWinRate weights each fill by the maker's own cash leg; a maker who buys the complementary "
                "token in a mint match puts up (1-p) per share against an aggressor paying p, so the same flow "
                "scores differently by routing"}

    res_c = run_variant("corrected", g_c, pool_c, args.fee_rate, hv["m_usdc_h1"], hv["m_usdc_h2"], sig_h, fit,
                        span_days, out / "corrected",
                        "makers = owners of maker-order fills; CPWinRate = aggressors' USDC-weighted win rate against them",
                        extra_rebates={"actual_share": ("actual_rule_weight", "Actual rule (fee-equivalent, modeled)", "#7a4fd6")},
                        h1_alt=hv["m_pre60"], h2_alt=hv["m_last60"])
    res_a = run_variant("all_rows", g_a, pool_a, args.fee_rate, hv["a_usdc_h1"], hv["a_usdc_h2"], sig_h, fit,
                        span_days, out / "all_rows",
                        "every `maker` field read as a liquidity provider (incl. taker-order records), `side` read as the counterparty's")
    tc, ta = res_c.pop("_table"), res_a.pop("_table")
    rep["corrected"], rep["all_rows"] = res_c, res_a

    # ---- what reading every row as a maker fill does
    never_made = w["m_n"] == 0
    both = tc.join(ta[["cp_winrate", "new_rebate_vw"]], rsuffix="_all_rows", how="inner")
    bb = both[(both["scored_usdc"] >= 1000)]
    rep["all_rows_reading"] = {
        "wallets_treated_as_makers": int(len(w)), "wallets_with_a_maker_fill": int((~never_made).sum()),
        "wallets_never_made_pct": float(never_made.mean() * 100),
        "all_rows_pool_share_to_wallets_that_never_made_pct": float(ta.loc[never_made.reindex(ta.index), "new_rebate_vw"].sum() / pool_a * 100),
        "all_rows_volume_from_taker_records_pct": float(w["t_usdc"].sum() / (w["t_usdc"].sum() + w["m_usdc"].sum()) * 100),
        "corr_cp_all_rows_vs_corrected": asar.wcorr(bb["cp_winrate_all_rows"], bb["cp_winrate"]),
        "corr_cp_all_rows_vs_corrected_volw": asar.wcorr(bb["cp_winrate_all_rows"], bb["cp_winrate"], bb["volume_usdc"]),
        "corr_rebate_share_all_rows_vs_corrected": asar.wcorr(bb["new_rebate_vw_all_rows"] / pool_a, bb["new_rebate_vw"] / pool_c),
    }

    # ---- what CPWinRate measures (corrected reading)
    pc = asar.price_confound(tc)
    tbl = pc.pop("by_cp_tercile")
    pc["by_cp_tercile"] = tbl.round(4).reset_index().astype({"group": str}).to_dict("records")
    rep["what_cp_measures"] = pc

    # persistence across the two halves of the tape
    h = hv.reindex(tc.index)
    ph = pd.DataFrame(index=tc.index)
    for k in ("h1", "h2"):
        sc = h[f"m_scored_usdc_{k}"]
        ph[f"sc_{k}"] = sc
        ph[f"cp_{k}"] = 1 - h[f"m_own_win_usdc_{k}"] / sc
        ph[f"exp_{k}"] = 1 - h[f"m_exp_own_usdc_{k}"] / sc
        ph[f"loss_{k}"] = -h[f"m_own_pnl_{k}"] / sc
    pers = []
    for thr in (1_000, 10_000, 100_000):
        q = ph[(ph["sc_h1"] >= thr) & (ph["sc_h2"] >= thr)]
        ex1, ex2 = q["cp_h1"] - q["exp_h1"], q["cp_h2"] - q["exp_h2"]
        pers.append({"min_scored_usdc_each_half": thr, "n_makers": int(len(q)),
                     "pearson_cp": asar.wcorr(q["cp_h1"], q["cp_h2"]),
                     "pearson_price_implied_cp": asar.wcorr(q["exp_h1"], q["exp_h2"]),
                     "pearson_excess_cp": asar.wcorr(ex1, ex2),
                     "pearson_loss_rate": asar.wcorr(q["loss_h1"], q["loss_h2"]),
                     "spearman_cp": float(q["cp_h1"].corr(q["cp_h2"], method="spearman")),
                     "spearman_excess_cp": float(ex1.corr(ex2, method="spearman")),
                     "spearman_loss_rate": float(q["loss_h1"].corr(q["loss_h2"], method="spearman"))})
    rep["persistence_split_half"] = pers

    # calibration of the counterparty's win rate by the price it paid (maker rows, scored)
    pb = con.sql(f"""SELECT qbin, sum(n) n, sum(usdc) usdc, sum(exp_cp_usdc) e, sum(cp_win_usdc) wv, sum(cp_pnl) pnl
                     FROM read_parquet('{(s / 's5_pricebkt' / '*.parquet').as_posix()}') WHERE NOT is_tk GROUP BY 1 ORDER BY 1""").df()
    pb["implied_prob_bin"] = pb["qbin"].map(lambda b: f"{b / 20:.2f}-{(b + 1) / 20:.2f}")
    pb["usdc_share_pct"] = pb["usdc"] / pb["usdc"].sum() * 100
    pb["price_implied_cp"] = pb["e"] / pb["usdc"]
    pb["realised_cp"] = pb["wv"] / pb["usdc"]
    pb["counterparty_profit_per_100usd"] = pb["pnl"] / pb["usdc"] * 100
    rep["cp_by_price"] = pb[["implied_prob_bin", "n", "usdc_share_pct", "price_implied_cp", "realised_cp",
                             "counterparty_profit_per_100usd"]].round(4).to_dict("records")
    rep["cp_by_price_corr_bins"] = asar.wcorr(pb["price_implied_cp"], pb["realised_cp"], pb["usdc"])

    # ---- who receives the pool: the RQ2 price correctors
    cp_path = _cfg.DATA_DIR / "export" / "rq2_v2_correctors.parquet"
    if cp_path.exists():
        cw = set(con.sql(f"SELECT lower(wallet) FROM read_parquet('{cp_path.as_posix()}')").df().iloc[:, 0])
        isc = tc.index.isin(cw)
        rep["rq2_correctors"] = {
            "n_correctors": len(cw), "n_correctors_with_maker_fills": int(isc.sum()),
            "share_of_maker_volume_pct": float(tc.loc[isc, "volume_usdc"].sum() / tc["volume_usdc"].sum() * 100),
            "share_pro_rata_pct": float(tc.loc[isc, "old_rebate_pro"].sum() / pool_c * 100),
            "share_actual_rule_pct": float(tc.loc[isc, "actual_rule_weight"].sum() / pool_c * 100),
            "share_asar_cp_x_volume_pct": float(tc.loc[isc, "new_rebate_vw"].sum() / pool_c * 100),
            "share_asar_pure_cp_pct": float(tc.loc[isc, "new_rebate"].sum() / pool_c * 100),
            "volw_cp_correctors": float(np.average(tc.loc[isc & tc["cp_winrate"].notna(), "cp_winrate"],
                                                    weights=tc.loc[isc & tc["cp_winrate"].notna(), "volume_usdc"])),
            "volw_cp_others": float(np.average(tc.loc[~isc & tc["cp_winrate"].notna(), "cp_winrate"],
                                                weights=tc.loc[~isc & tc["cp_winrate"].notna(), "volume_usdc"])),
            "share_all_rows_pct": float(ta.loc[ta.index.isin(cw), "new_rebate_vw"].sum() / pool_a * 100)}

    # concentration of the reallocation
    srt = tc["new_rebate_vw"].sort_values(ascending=False)
    spro = tc["old_rebate_pro"].sort_values(ascending=False)
    rep["concentration"] = {f"top{k}_share_asar_pct": float(srt.head(k).sum() / pool_c * 100) for k in (10, 100, 1000)}
    rep["concentration"].update({f"top{k}_share_pro_rata_pct": float(spro.head(k).sum() / pool_c * 100) for k in (10, 100, 1000)})

    # ---- wash-trade economics under the fee schedule actually charged
    # A self-matched pair (own maker sells a token at price q to own taker) is flat: the maker's loss is the
    # taker's gain, so it carries no inventory risk. Its cost is the taker fee feeRate*q*(1-q)*shares, i.e.
    # feeRate*(1-q) per USDC traded; its expected CPWinRate is q; ASAR pays pool/W per unit of CP x volume.
    sc = tc[tc["cp_winrate"].notna()]
    w_c = float((sc["cp_winrate"] * sc["volume_usdc"]).sum())
    k_real = real_pool / w_c
    cap_real = 2 * real_pool / len(sc)
    rows = []
    for f in (0.07, 0.05, 0.04, 0.0):
        for q in (0.50, 0.80, 0.90, 0.95, 0.99):
            gain, cost = q * k_real, f * (1 - q)
            v_cap = cap_real / gain
            rows.append({"feeRate": f, "price_q": q, "rebate_per_usdc": gain, "fee_per_usdc": cost,
                         "net_per_usdc": gain - cost, "wash_usdc_to_hit_cap": v_cap,
                         "net_per_account_at_cap": cap_real - cost * v_cap})
    rep["wash_trade_actual_fee_schedule"] = {
        "rebate_pool": real_pool, "W_cp_x_volume": w_c, "rebate_per_unit_cp_volume": k_real,
        "cap_per_account_2x_mean": cap_real,
        "breakeven_price_by_feeRate": {str(f): (f / (f + k_real) if f > 0 else 0.0) for f in (0.07, 0.05, 0.04, 0.0)},
        "scored_maker_volume_pct_at_implied_prob_ge_0.90": float(pb.loc[pb["qbin"] >= 18, "usdc"].sum() / pb["usdc"].sum() * 100),
        "grid": rows,
        "note": "rebate pool = rho x fees actually charged (the reference model assumes 100% of a flat 2% fee); "
                "the flat-fee cost and the time-lock inventory cost do not apply to a self-matched pair"}

    # the exit-candidate rebates at the rebate pool actually available (nominal pool / scale)
    scale = pool_c / real_pool
    st3 = rep["corrected"]["stage3"]
    rep["exit_candidates_at_actual_pool"] = {
        "n": st3["n_exit"], "avg_pro_rata_usdc": st3["avg_old_pro"] / scale, "avg_asar_usdc": st3["avg_asar"] / scale,
        "avg_difference_usdc": (st3["avg_asar"] - st3["avg_old_pro"]) / scale, "window_days": span_days}

    Path(args.json).write_text(json.dumps(rep, indent=1, default=float))
    print(f"wrote {args.json} and {out}", flush=True)
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
