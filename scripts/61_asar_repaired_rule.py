#!/usr/bin/env python
"""ASAR repaired score, step 2: which price-neutral score is repeatable, and what a bounded rule does.

Reads the stores of `scripts/58` and `scripts/60` and answers, in order:

  1. Reconciliation: the range-partitioned markout totals against the committed whole-tape figures of
     `scripts/40` (docs/maker_markout.json), in that script's universe when `s6_totals_all/` exists.
  2. Price neutrality: rank correlation of each candidate score with the price level of the maker's
     fills, across makers.
  3. Repeatability: the same maker's score on even vs odd UTC days and on the first vs second half of
     the tape. Candidates: the counterparty win rate, its price-implied part, the win rate
     with the price removed, the same surprise weighted by its standard deviation, the realised loss
     rate, the short-horizon adverse move, and the adverse move benchmarked by price bin.
  4. Targeting: does a score measured in the first half pick the makers who are picked off in the second?
  5. The repaired rule. Score: the maker's adverse move after its fills, each fill clipped, weighted by
     the fee it generated, minus the platform average for fills at the same price and fee class
     (leave-one-out). Rebate = today's fee-based rebate x a multiplier that is linear in the score
     inside a band, renormalised to the same pool. Who gains, how much, and the bounds on self-matched
     trades.

Writes data/export/asar_rq3/repaired/ and docs/asar_rq3_repaired.json.

  systemd-run --user --scope -p MemoryMax=6G -p MemorySwapMax=0 \\
      .venv/bin/python scripts/61_asar_repaired_rule.py --memory-limit 3GB
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import duckdb                                   # noqa: E402
import numpy as np                              # noqa: E402
import pandas as pd                             # noqa: E402
from intellifi import asar, config as _cfg      # noqa: E402

CLIPS = (1, 2, 5)                                # cents, as written by scripts/60
S6_COLS = ["n", "usdc", "fee_equiv", "rebate_model", "scored_usdc", "ex_usdc", "z_usdc", "loss",
           "n_60", "sh_60", "fee_60", "dol_60", "fdolw2_60", "n_300", "sh_300", "dol_300", "n_3600", "sh_3600", "dol_3600"]
SPLITS = {"all": "TRUE", "h1": "day_idx <= {mid}", "h2": "day_idx > {mid}", "ev": "day_idx % 2 = 0", "od": "day_idx % 2 = 1"}


def load_makers(con, store: Path, mid: int) -> pd.DataFrame:
    sel = ", ".join(f"sum(CASE WHEN {cond.format(mid=mid)} THEN {c} END) {c}_{tag}"
                    for tag, cond in SPLITS.items() for c in S6_COLS)
    a = con.sql(f"SELECT wallet, hash(wallet) wid, {sel} FROM read_parquet('{(store / 's6_makerday' / '*.parquet').as_posix()}') "
                "GROUP BY wallet").df()
    sel2 = ", ".join(f"sum(CASE WHEN {cond.format(mid=mid)} THEN scored_usdc - own_win_usdc END) cpw_{tag}, "
                     f"sum(CASE WHEN {cond.format(mid=mid)} THEN scored_usdc - exp_own_usdc END) expcp_{tag}"
                     for tag, cond in SPLITS.items())
    b = con.sql(f"SELECT wallet, {sel2} FROM read_parquet('{(store / 's2_walletday' / '*.parquet').as_posix()}') "
                "WHERE NOT is_tk GROUP BY wallet").df()
    return a.merge(b, on="wallet", how="left").set_index("wallet").fillna(0.0)


def load_cells(con, store: Path, num: str, den: str, cnt: str) -> pd.DataFrame:
    """One row per (maker, day parity, half, price bin, fee class) for one score variant."""
    return con.sql(f"""SELECT hash(wallet) wallet, par, half, pbin, fr, sum({num}) num, sum({den}) den, sum({cnt}) cnt
                       FROM read_parquet('{(store / 's7_makerbin' / '*.parquet').as_posix()}')
                       GROUP BY ALL HAVING sum({den}) > 0""").df()


def relative_sums(cells: pd.DataFrame, keys: tuple[str, ...], name: str) -> pd.DataFrame:
    """Per-maker sums of the benchmarked adverse move on each sample split (benchmark = whole period)."""
    c = asar.relative_adverse_cells(cells, keys=keys)
    c = c[c["bench"].notna()]
    parts = []
    for tag, m in (("all", None), ("ev", c["par"] == 0), ("od", c["par"] == 1), ("h1", ~c["half"]), ("h2", c["half"])):
        g = (c if m is None else c[m]).groupby("wallet")[["excess", "den", "cnt"]].sum()
        parts.append(g.rename(columns={"excess": f"x_{name}_{tag}", "den": f"d_{name}_{tag}", "cnt": f"c_{name}_{tag}"}))
    return pd.concat(parts, axis=1)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--store", default=str(_cfg.PARQUET_DIR / "asar"))
    ap.add_argument("--out", default=str(_cfg.DATA_DIR / "export" / "asar_rq3" / "repaired"))
    ap.add_argument("--json", default=str(REPO / "docs" / "asar_rq3_repaired.json"))
    ap.add_argument("--forward", default="w", choices=("w", "60"), help="forward price of the rule's score: "
                    "w = volume-weighted five-minute window with volume-capped weights, 60 = first trade >= 60 s later")
    ap.add_argument("--clip", type=int, default=1, choices=CLIPS, help="per-fill clip of the adverse move, cents")
    ap.add_argument("--beta", type=float, default=None, help="the multiplier spans [1 - beta, 1 + beta]; default: the "
                    "largest of 0.5, 0.4, 0.3, 0.25, 0.2, 0.15, 0.1 for which raising one's own score with "
                    "self-matched fills costs at least --safety times what it gains, in the worst price cell")
    ap.add_argument("--safety", type=float, default=1.25)
    ap.add_argument("--cap", type=float, default=None, help="relative score (cents) earning the full tilt; "
                    "default: 90th percentile of the absolute score among makers with a usable score")
    ap.add_argument("--min-fills", type=int, default=1000, help="matched fills for a usable score")
    ap.add_argument("--memory-limit", default="3GB")
    ap.add_argument("--threads", type=int, default=4)
    args = ap.parse_args()
    store, out = Path(args.store), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(f"PRAGMA memory_limit='{args.memory_limit}'")
    con.execute(f"SET threads={args.threads}")
    con.execute("SET preserve_insertion_order=false")
    s6 = f"read_parquet('{(store / 's6_makerday' / '*.parquet').as_posix()}')"
    rep: dict = {"scope": "v2 tape, maker-order fills on the two exchanges, deduplicated"}

    # ---- 1. reconciliation against the committed whole-tape markout (scripts/40)
    committed = json.loads((REPO / "docs" / "maker_markout.json").read_text())
    ref = {c["horizon_s"]: c for c in committed["curve"]}
    rec = {}
    for label, d in (("two_exchanges", "s6_totals"), ("all_emitters_as_scripts_40", "s6_totals_all")):
        if not (store / d).exists() or not list((store / d).glob("*.parquet")):
            continue
        tot = con.sql(f"""SELECT horizon_s, sum(n_maker_fills) n_m, sum(cov) cov, sum(sum_sh) sh, sum(sum_dol) dol,
                                 sum(neg) neg, sum(sum_gap) gap, count(*) n_ranges
                          FROM read_parquet('{(store / d / '*.parquet').as_posix()}') GROUP BY 1 ORDER BY 1""").df()
        rec[label] = [{
            "horizon_s": int(r.horizon_s), "ranges": int(r.n_ranges), "maker_fills": int(r.n_m),
            "maker_fills_committed": committed["n_maker_fills"], "matched_fills": int(r.cov),
            "matched_fills_committed": ref[int(r.horizon_s)]["coverage"], "dollar_markout": float(r.dol),
            "dollar_markout_committed": ref[int(r.horizon_s)]["total_dollar_markout"],
            "frac_negative": float(r.neg / r.cov), "frac_negative_committed": ref[int(r.horizon_s)]["frac_negative"],
            "mean_gap_s": float(r.gap / r.cov), "mean_gap_s_committed": ref[int(r.horizon_s)]["mean_gap_s"],
            "exact": bool(int(r.n_m) == committed["n_maker_fills"] and int(r.cov) == ref[int(r.horizon_s)]["coverage"]
                          and abs(r.dol - ref[int(r.horizon_s)]["total_dollar_markout"]) < 1e-3)} for r in tot.itertuples()]
    rep["reconciliation"] = rec
    for label, rows in rec.items():
        print(label)
        print(pd.DataFrame(rows)[["horizon_s", "maker_fills", "maker_fills_committed", "matched_fills",
                                  "matched_fills_committed", "dollar_markout", "dollar_markout_committed", "exact"]].to_string(index=False), flush=True)

    d0, d1 = con.sql(f"SELECT min(day_idx), max(day_idx) FROM {s6}").fetchone()
    mid = (d0 + d1) // 2
    done7 = store / "markout_done_s7.json"
    if done7.exists():
        mid7 = json.loads(done7.read_text())["mid_day"]
        if mid7 != mid:
            raise SystemExit(f"half split differs between stores: s6 midpoint {mid}, s7 written with {mid7}")
    A = load_makers(con, store, mid)
    rep["n_makers"] = int(len(A))
    rep["split"] = {"first_day_idx": int(d0), "last_day_idx": int(d1), "first_half_through_day_idx": int(mid)}

    # ---- benchmarked variants from the price-bin store
    fw = args.forward
    variants = {f"rel_{f}_clip{c}": (f"advc{c}_fee_{f}", f"fee_{f}", f"n_{f}", ("pbin", "fr"))
                for f in ("w", "60") for c in CLIPS}
    variants[f"rel_{fw}_raw"] = (f"adv_fee_{fw}", f"fee_{fw}", f"n_{fw}", ("pbin", "fr"))
    variants[f"rel_{fw}_clip{args.clip}_price_only"] = (f"advc{args.clip}_fee_{fw}", f"fee_{fw}", f"n_{fw}", ("pbin",))
    RULE = f"rel_{fw}_clip{args.clip}"
    cells_rule = None
    for name, (num, den, cnt, keys) in variants.items():
        cells = load_cells(con, store, num, den, cnt)
        A = A.join(relative_sums(cells, keys, name), on="wid")
        if name == RULE:
            cells_rule = cells
        else:
            del cells
    A = A.fillna(0.0)

    scores = {"raw_cp_win_rate": ("cpw", "scored_usdc", 1.0), "price_implied_part": ("expcp", "scored_usdc", 1.0),
              "win_rate_minus_price": ("ex_usdc", "scored_usdc", 1.0),
              "surprise_weighted_by_sd": ("z_usdc", "scored_usdc", 1.0), "loss_rate_to_resolution": ("loss", "scored_usdc", 1.0),
              "adverse_move_60s_unclipped": ("dol_60", "sh_60", -1.0),
              "adverse_move_300s_unclipped": ("dol_300", "sh_300", -1.0),
              "adverse_move_3600s_unclipped": ("dol_3600", "sh_3600", -1.0),
              "adverse_move_60s_clip2_not_benchmarked": ("fdolw2_60", "fee_60", -1.0)}
    for name in variants:
        scores[name] = (f"x_{name}", f"d_{name}", 1.0)

    def sc(tag: str, name: str, df: pd.DataFrame = A) -> pd.Series:
        num, den, sign = scores[name]
        return sign * df[f"{num}_{tag}"] / df[f"{den}_{tag}"].where(df[f"{den}_{tag}"] > 0)

    cnt = f"c_{RULE}"                                          # matched fills behind the rule's score

    # ---- 2. price neutrality across makers (full period)
    big = A[(A["scored_usdc_all"] >= 1e4) & (A[f"{cnt}_all"] >= args.min_fills)]
    pl = sc("all", "price_implied_part", big)
    rep["price_neutrality_spearman_with_price_level"] = {
        "n_makers": int(len(big)), **{k: float(sc("all", k, big).corr(pl, method="spearman")) for k in scores}}
    # the same association with every maker weighted by the rebate base it holds (the rule moves money, not makers)
    rep["price_neutrality_base_weighted_pearson"] = {
        k: asar.wcorr(sc("all", k, big), pl, big["rebate_model_all"]) for k in scores}

    # ---- 3. repeatability on disjoint days, same makers for every score
    rel = []
    for a, b, lab in (("ev", "od", "even vs odd days"), ("h1", "h2", "first vs second half")):
        for usd, nf in ((1e3, 100), (1e4, 1000), (1e5, 10000)):
            m = ((A[f"scored_usdc_{a}"] >= usd) & (A[f"scored_usdc_{b}"] >= usd)
                 & (A[f"{cnt}_{a}"] >= nf) & (A[f"{cnt}_{b}"] >= nf))
            r = asar.split_reliability(A, a, b, scores, m)
            row = {"split": lab, "min_scored_usdc_each_side": usd, "min_matched_fills_each_side": nf,
                   "n_makers": r["n_makers"],
                   "share_of_maker_volume_pct": float(A.loc[m, "usdc_all"].sum() / A["usdc_all"].sum() * 100)}
            for k in scores:
                row[f"{k}_spearman"] = r[k]["spearman"]
                row[f"{k}_pearson"] = r[k]["pearson"]
            rel.append(row)
    rep["repeatability"] = rel
    rel_df = pd.DataFrame(rel)
    show_keys = ("raw_cp_win_rate", "price_implied_part", "win_rate_minus_price", "surprise_weighted_by_sd",
                 "loss_rate_to_resolution", "adverse_move_60s_unclipped", "adverse_move_60s_clip2_not_benchmarked", RULE)
    short = {"raw_cp_win_rate": "cp_win", "price_implied_part": "price_part", "win_rate_minus_price": "win-price",
             "surprise_weighted_by_sd": "sd_wtd", "loss_rate_to_resolution": "loss_rate",
             "adverse_move_60s_unclipped": "adv60_raw", "adverse_move_60s_clip2_not_benchmarked": "adv60_clip_nobench", RULE: "RULE"}
    tbl = rel_df[["split", "n_makers"] + [f"{k}_spearman" for k in show_keys]].rename(
        columns={f"{k}_spearman": short[k] for k in show_keys})
    print("\nrepeatability (Spearman)\n" + tbl.round(3).to_string(index=False), flush=True)
    pn, pnw = rep["price_neutrality_spearman_with_price_level"], rep["price_neutrality_base_weighted_pearson"]
    mid_row = rel_df[(rel_df["split"] == "even vs odd days") & (rel_df["min_scored_usdc_each_side"] == 1e4)].iloc[0]
    print(f"\nbenchmarked variants ({int(mid_row['n_makers']):,} makers for repeatability, {pn['n_makers']:,} for price level)")
    for k in variants:
        print(f"  {k:28s} repeat even/odd {mid_row[f'{k}_spearman']:.3f}   with price level: Spearman {pn[k]:+.3f}, "
              f"base-weighted {pnw[k]:+.3f}", flush=True)
    print("  other scores, Spearman with price level: " + "  ".join(f"{short.get(k, k)}={pn[k]:+.3f}" for k in scores if k not in variants), flush=True)

    # fills needed for the rule's score to be half signal: r = n / (n + k)  ->  k = n (1 - r) / r
    kk = []
    for lo, hi in ((100, 300), (300, 1000), (1000, 3000), (3000, 10000), (10000, 10**9)):
        m = (A[f"{cnt}_ev"].between(lo, hi - 1)) & (A[f"{cnt}_od"].between(lo, hi - 1))
        if m.sum() < 200:
            continue
        r = float(sc("ev", RULE, A[m]).corr(sc("od", RULE, A[m])))
        nbar = float((A.loc[m, f"{cnt}_ev"] + A.loc[m, f"{cnt}_od"]).mean() / 2)
        kk.append({"fills_each_side": f"{lo}-{hi - 1}" if hi < 10**9 else f">={lo}", "n_makers": int(m.sum()),
                   "mean_fills_each_side": nbar, "pearson": r, "implied_k": nbar * (1 - r) / r if r > 0 else None})
    rep["rule_score_reliability_by_fill_count"] = kk
    ks = [r["implied_k"] for r in kk if r["implied_k"]]
    k_shrink = float(np.median(ks)) if ks else 1000.0
    rep["shrinkage_k_fills"] = k_shrink

    # ---- 4. targeting: first-half score -> second-half outcomes
    m = ((A["scored_usdc_h1"] >= 1e4) & (A["scored_usdc_h2"] >= 1e4)
         & (A[f"{cnt}_h1"] >= args.min_fills) & (A[f"{cnt}_h2"] >= args.min_fills))
    q = A[m]
    outc = {"h2_rule_score_cents": (f"x_{RULE}_h2", f"d_{RULE}_h2", 100.0),
            "h2_adverse_move_60s_unclipped_cents_per_share": ("dol_60_h2", "sh_60_h2", -100.0),
            "h2_loss_to_resolution_per_100usd": ("loss_h2", "scored_usdc_h2", 100.0)}
    tg = {"n_makers": int(len(q))}
    for k in ("raw_cp_win_rate", "win_rate_minus_price", "surprise_weighted_by_sd", "loss_rate_to_resolution",
              "adverse_move_60s_unclipped", RULE):
        tg[k] = asar.followup_by_score(q, sc("h1", k, q), outc)
    rep["first_half_score_vs_second_half_outcome"] = tg
    print(f"\nfirst-half score -> second-half outcome, bottom fifth vs top fifth of {len(q):,} makers")
    for k, v in tg.items():
        if isinstance(v, dict):
            print(f"  {short.get(k, k):12s} " + "  ".join(f"{o[3:16]}: {x['bottom_group']:+.3f} -> {x['top_group']:+.3f} (rho {x['spearman']:+.2f})"
                                                           for o, x in v.items()), flush=True)

    # ---- 5. the repaired rule on the full period
    pools = json.loads((REPO / "docs" / "asar_rq3.json").read_text())["pools"]
    pool = float(pools["rebate_pool_actual_fees_x_rho"])
    fee_scale = float(pools["actual_taker_fees"]) / float(A["fee_equiv_all"].sum())     # modeled -> charged fees
    g = pd.DataFrame(index=A.index)
    g["volume_usdc"] = A["usdc_all"]
    g["fees_generated"] = A["fee_equiv_all"] * fee_scale
    g["matched_fills"] = A[f"{cnt}_all"]
    g["score_cents"] = 100 * sc("all", RULE)
    g["adverse_60s_cents_per_share"] = 100 * sc("all", "adverse_move_60s_unclipped")
    g["adverse_60s_usdc"] = -A["dol_60_all"]
    g["rebate_today"] = pool * A["rebate_model_all"] / A["rebate_model_all"].sum()
    usable = (g["matched_fills"] >= args.min_fills) & g["score_cents"].notna()
    us = g.loc[usable, "score_cents"]
    cap_c = float(args.cap) if args.cap else float(us.abs().quantile(0.90))
    wts = g.loc[usable, "rebate_today"]
    rep["score_distribution"] = {
        "n_usable": int(usable.sum()), "usable_share_of_rebate_base_pct": float(wts.sum() / pool * 100),
        "usable_share_of_maker_volume_pct": float(g.loc[usable, "volume_usdc"].sum() / g["volume_usdc"].sum() * 100),
        "quantiles_cents": {f"p{int(x * 100)}": float(us.quantile(x)) for x in (0.01, 0.1, 0.25, 0.5, 0.75, 0.9, 0.99)},
        "base_weighted_mean_cents": float(np.average(us, weights=wts)),
        "cap_cents": cap_c, "share_beyond_cap_pct": float((us.abs() >= cap_c).mean() * 100)}

    def run_rule(beta: float, symmetric: bool) -> tuple[dict, pd.Series, pd.Series]:
        mult = asar.markout_multiplier(g["score_cents"].where(usable), g["matched_fills"], cap_c, beta, k_shrink, symmetric)
        new = asar.allocate_tilted(g["rebate_today"], mult, pool)
        norm = float((g["rebate_today"] * mult).sum() / pool)
        rate = (new / g["fees_generated"]).where(g["fees_generated"] >= 100)
        gain = new - g["rebate_today"]
        up, dn = usable & (g["score_cents"] > 0), usable & (g["score_cents"] <= 0)
        absn = usable & (g["adverse_60s_usdc"] > 0)            # net picked off in absolute terms
        return {
            "beta": beta, "symmetric": symmetric, "multiplier_range": [1 - beta if symmetric else 1.0, 1 + beta],
            "normalisation": norm, "pool_moved_pct": float(gain.clip(lower=0).sum() / pool * 100),
            "max_rebate_as_share_of_fees_generated": float(rate.max()),
            "n_more_picked_off_than_peers": int(up.sum()), "n_less": int(dn.sum()),
            "share_today_more_picked_off_pct": float(g.loc[up, "rebate_today"].sum() / pool * 100),
            "share_new_more_picked_off_pct": float(new[up].sum() / pool * 100),
            "share_today_less_picked_off_pct": float(g.loc[dn, "rebate_today"].sum() / pool * 100),
            "share_new_less_picked_off_pct": float(new[dn].sum() / pool * 100),
            "share_today_no_usable_score_pct": float(g.loc[~usable, "rebate_today"].sum() / pool * 100),
            "share_new_no_usable_score_pct": float(new[~usable].sum() / pool * 100),
            "n_net_picked_off_absolute": int(absn.sum()),
            "share_today_net_picked_off_absolute_pct": float(g.loc[absn, "rebate_today"].sum() / pool * 100),
            "share_new_net_picked_off_absolute_pct": float(new[absn].sum() / pool * 100),
            "net_picked_off_adverse_usdc": float(g.loc[absn, "adverse_60s_usdc"].sum()),
            "net_picked_off_rebate_change_usdc": float(gain[absn].sum()),
        }, mult, new

    # beta: a self-matched fill can deviate from its cell benchmark by at most 2 x clip (benchmark at -clip), so
    # the worst-case bound uses that; pick the largest tilt that stays unprofitable to fake with a safety margin
    rho = float(con.sql(f"SELECT max(rho) FROM read_parquet('{(store / 'token_map.parquet').as_posix()}')").fetchone()[0])
    cands = [args.beta] if args.beta else [0.5, 0.4, 0.3, 0.25, 0.2, 0.15, 0.1]
    beta_tbl = []
    for b in cands:
        rule, mult, new = run_rule(b, True)
        bd = asar.score_raising_cost_gain(cap_c / 100, args.clip / 100, -args.clip / 100, rho, b, rule["normalisation"], True)
        beta_tbl.append({"beta": b, "worst_case_cost_over_gain": bd["min_cost_over_gain"], "pool_moved_pct": rule["pool_moved_pct"]})
        if bd["min_cost_over_gain"] >= args.safety or b == cands[-1]:
            break
    args.beta = b
    g["multiplier"], g["rebate_repaired"] = mult, new
    alt, _, _ = run_rule(1.0, False)
    rep["rule"] = {"score": RULE, "forward_price": "five-minute volume-weighted window, volume-capped weights" if fw == "w"
                   else "first taker trade at least 60 s later", "clip_cents": args.clip, "cap_cents": cap_c,
                   "shrinkage_k_fills": k_shrink, "min_fills": args.min_fills, "pool_usdc": pool, "main": rule,
                   "beta_selection": beta_tbl, "safety_factor_required": args.safety,
                   "one_sided_beta_1_for_comparison": alt,
                   "formula": "rebate_i = pool * base_i * m_i / sum(base * m); base_i = today's fee-based rebate; "
                              "m_i = 1 + beta * clamp(s_i / cap, -1, 1) * n_i / (n_i + k); s_i = fee-weighted mean over the "
                              "maker's fills of [clipped adverse move - leave-one-out platform mean of the clipped adverse "
                              "move for fills in the same price bin and fee class]"}

    srt_new, srt_old = g["rebate_repaired"].sort_values(ascending=False), g["rebate_today"].sort_values(ascending=False)
    rep["concentration"] = {**{f"top{k}_today_pct": float(srt_old.head(k).sum() / pool * 100) for k in (10, 100, 1000)},
                            **{f"top{k}_repaired_pct": float(srt_new.head(k).sum() / pool * 100) for k in (10, 100, 1000)}}
    cp_path = _cfg.DATA_DIR / "export" / "rq2_v2_correctors.parquet"
    if cp_path.exists():
        cw = set(con.sql(f"SELECT lower(wallet) FROM read_parquet('{cp_path.as_posix()}')").df().iloc[:, 0])
        isc = g.index.isin(cw)
        cu, ou = isc & usable, ~isc & usable
        rep["rq2_correctors"] = {
            "n_listed": len(cw), "n_with_maker_fills": int(isc.sum()), "n_with_usable_score": int(cu.sum()),
            "share_of_maker_volume_pct": float(g.loc[isc, "volume_usdc"].sum() / g["volume_usdc"].sum() * 100),
            "share_today_pct": float(g.loc[isc, "rebate_today"].sum() / pool * 100),
            "share_repaired_pct": float(g.loc[isc, "rebate_repaired"].sum() / pool * 100),
            "rule_score_cents_correctors": float(100 * A.loc[cu, f"x_{RULE}_all"].sum() / A.loc[cu, f"d_{RULE}_all"].sum()),
            "rule_score_cents_others": float(100 * A.loc[ou, f"x_{RULE}_all"].sum() / A.loc[ou, f"d_{RULE}_all"].sum()),
            "adverse_60s_cents_per_share_correctors": float(-100 * A.loc[cu, "dol_60_all"].sum() / A.loc[cu, "sh_60_all"].sum()),
            "adverse_60s_cents_per_share_others": float(-100 * A.loc[ou, "dol_60_all"].sum() / A.loc[ou, "sh_60_all"].sum())}
    act = g[g["volume_usdc"] > 0]
    p50, p95 = act["volume_usdc"].quantile([0.5, 0.95])
    midt = act[(act["volume_usdc"] >= p50) & (act["volume_usdc"] <= p95)]
    h1v, h2v = A.loc[midt.index, "usdc_h1"], A.loc[midt.index, "usdc_h2"]
    ex = midt[(h1v >= 500) & (h2v < 0.1 * h1v)]
    rep["mid_tier"] = {"p50_usdc": float(p50), "p95_usdc": float(p95), "n": int(len(midt)),
                       "share_of_pool_today_pct": float(midt["rebate_today"].sum() / pool * 100),
                       "share_of_pool_repaired_pct": float(midt["rebate_repaired"].sum() / pool * 100),
                       "avg_rebate_today": float(midt["rebate_today"].mean()), "avg_rebate_repaired": float(midt["rebate_repaired"].mean()),
                       "n_with_usable_score": int((midt["matched_fills"] >= args.min_fills).sum()),
                       "n_exit_candidates": int(len(ex)), "exit_avg_rebate_today": float(ex["rebate_today"].mean()),
                       "exit_avg_rebate_repaired": float(ex["rebate_repaired"].mean()),
                       "exit_with_usable_score": int((ex["matched_fills"] >= args.min_fills).sum())}

    # live version: score and benchmark from the first half only, paid on second-half fees
    c1 = asar.relative_adverse_cells(cells_rule[~cells_rule["half"]])
    c2 = asar.relative_adverse_cells(cells_rule[cells_rule["half"]])
    s1 = c1[c1["bench"].notna()].groupby("wallet")[["excess", "den", "cnt"]].sum()
    s2 = c2[c2["bench"].notna()].groupby("wallet")[["excess", "den", "cnt"]].sum()
    L = A[["wid", "rebate_model_h2", "dol_60_h2", "sh_60_h2", "loss_h2", "scored_usdc_h2"]].join(s1.add_suffix("_1"), on="wid").join(s2.add_suffix("_2"), on="wid")
    L[["cnt_1", "cnt_2"]] = L[["cnt_1", "cnt_2"]].fillna(0.0)
    sc1 = (100 * L["excess_1"] / L["den_1"]).where(L["cnt_1"] >= args.min_fills)
    m1 = asar.markout_multiplier(sc1, L["cnt_1"], cap_c, args.beta, k_shrink, symmetric=True)
    base2 = L["rebate_model_h2"] / L["rebate_model_h2"].sum()
    new2 = base2 * m1 / (base2 * m1).sum()
    has2 = L["den_2"] > 0
    up, dn = (m1 > 1 + args.beta / 4) & has2, (m1 < 1 - args.beta / 4) & has2

    def pooled(mask: pd.Series) -> dict:
        return {"n_makers": int(mask.sum()), "share_of_h2_base_pct": float(base2[mask].sum() * 100),
                "h2_rule_score_cents": float(100 * L.loc[mask, "excess_2"].sum() / L.loc[mask, "den_2"].sum()),
                "h2_adverse_60s_unclipped_cents_per_share": float(-100 * L.loc[mask, "dol_60_h2"].sum() / L.loc[mask, "sh_60_h2"].sum()),
                "h2_loss_to_resolution_per_100usd": float(100 * L.loc[mask, "loss_h2"].sum() / L.loc[mask, "scored_usdc_h2"].sum())}
    both = (L["cnt_1"] >= args.min_fills) & (L["cnt_2"] >= args.min_fills)
    sc2 = 100 * L["excess_2"] / L["den_2"]
    gain2 = (new2 - base2)
    rep["live_test_first_half_score_paid_on_second_half"] = {
        "raised": pooled(up), "lowered": pooled(dn),
        "spearman_h1_score_h2_score": float(sc1[both].corr(sc2[both], method="spearman")), "n_both": int(both.sum()),
        "pool_moved_pct": float(gain2.clip(lower=0).sum() * 100),
        "share_of_raise_to_makers_more_picked_off_than_peers_in_h2_pct":
            float(gain2[(gain2 > 0) & has2 & (sc2 > 0)].sum() / gain2[gain2 > 0].sum() * 100),
        "share_of_h2_base_held_by_those_makers_pct": float(base2[has2 & (sc2 > 0)].sum() / base2[has2].sum() * 100)}

    # ---- self-matched trades under the repaired rule
    cellmean = cells_rule.groupby(["pbin", "fr"])[["num", "den"]].sum()
    bench_obs = float((cellmean["num"] / cellmean["den"])[cellmean["den"] >= 1e-3 * cellmean["den"].sum()].min())
    bench_min = -args.clip / 100                              # worst case, whatever the cell
    bound = asar.score_raising_cost_gain(cap_c / 100, args.clip / 100, bench_min, rho, args.beta, rule["normalisation"], True)
    rep["self_matched_trade"] = {
        "largest_category_rebate_share": rho,
        "max_rebate_per_usdc_of_fee_paid_bound": bound["max_rebate_per_usdc_of_fee"],
        "max_rebate_per_usdc_of_fee_observed": rule["max_rebate_as_share_of_fees_generated"],
        "net_per_usdc_of_fee_paid_at_best": bound["max_rebate_per_usdc_of_fee"] - 1,
        "raising_own_score": {**bound, "worst_case_cell_benchmark_cents": bench_min * 100,
                              "lowest_observed_cell_benchmark_cents": bench_obs * 100, "clip_cents": args.clip,
                              "cap_cents": cap_c, "profitable": bool(bound["min_cost_over_gain"] < 1),
                              "by_clip": {f"clip_{c}c": asar.score_raising_cost_gain(cap_c / 100, c / 100, -c / 100, rho, args.beta,
                                                                                    rule["normalisation"], True)["min_cost_over_gain"]
                                          for c in CLIPS}}}

    # genuinely worse quoting: a score higher by d cents costs d cents per share in real losses and returns at most
    # rho * beta * (d / cap) * fee per share, with fee per share <= max feeRate x 0.25
    fr_max = float(con.sql(f"SELECT max(feeRate) FROM read_parquet('{(store / 'token_map.parquet').as_posix()}')").fetchone()[0])
    rep["quoting_worse_on_purpose"] = {
        "max_fee_cents_per_share": fr_max * 25, "loss_over_gain_at_least": cap_c / (rho * args.beta * fr_max * 25 / rule["normalisation"])}

    # by price bin: the clipped move before benchmarking (the artifact) and after (zero by construction)
    cb = asar.relative_adverse_cells(cells_rule)
    byb = cb.groupby("pbin").apply(lambda s: pd.Series({
        "share_of_weight_pct": s["den"].sum() / cb["den"].sum() * 100,
        "clipped_adverse_cents": 100 * s["num"].sum() / s["den"].sum(),
        "after_benchmark_cents": 100 * s.loc[s["bench"].notna(), "excess"].sum() / s.loc[s["bench"].notna(), "den"].sum()}),
        include_groups=False)
    rep["rule_score_by_price_bin"] = byb.round(5).reset_index().to_dict("records")

    # ---- outputs
    g.sort_values("rebate_repaired", ascending=False).to_csv(out / "asar_repaired_makers.csv")
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        r0 = rel_df[(rel_df["split"] == "even vs odd days") & (rel_df["min_scored_usdc_each_side"] == 1e4)].iloc[0]
        items = [("Counterparty win rate", "raw_cp_win_rate", "#8a8f98"),
                 ("of which: price level of the fills", "price_implied_part", "#8a8f98"),
                 ("Win rate minus price", "win_rate_minus_price", "#0072B2"),
                 ("Surprise weighted by its noise", "surprise_weighted_by_sd", "#0072B2"),
                 ("Loss rate to resolution", "loss_rate_to_resolution", "#0072B2"),
                 ("Adverse move after the fill, benchmarked by price", RULE, "#D55E00")]
        fig, ax = plt.subplots(figsize=(8.4, 3.6))
        vals = [r0[f"{k}_spearman"] for _, k, _ in items]
        ax.barh(range(len(items)), vals, color=[c for *_, c in items], height=0.62)
        for i, val in enumerate(vals):
            ax.text(max(val, 0) + 0.012, i, f"{val:.2f}", va="center", fontsize=9)
        ax.set_yticks(range(len(items)), [t for t, *_ in items], fontsize=9)
        ax.invert_yaxis()
        ax.set_xlim(0, 1.05)
        ax.set_xlabel("rank correlation of a maker's score on even days with its score on odd days", fontsize=9)
        ax.set_title(f"How much of each score repeats ({int(r0['n_makers']):,} makers)", fontsize=10, loc="left")
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        ax.grid(axis="x", alpha=0.25)
        fig.tight_layout()
        fig.savefig(out / "fig_score_repeatability.png", dpi=160)
        plt.close(fig)
    except Exception as e:                                   # the figure is a convenience, never a blocker
        print("figure skipped:", e)

    lt, mt, sm, sd = rep["live_test_first_half_score_paid_on_second_half"], rep["mid_tier"], rep["self_matched_trade"], rep["score_distribution"]
    cr = rep.get("rq2_correctors", {})
    (out / "asar_repaired_summary.txt").write_text(f"""ASAR repaired rule ({rep['n_makers']:,} makers)
pool (fees charged x rebate share): ${pool:,.0f}
score: {rep['rule']['forward_price']}; per-fill clip {args.clip} c; fee-weighted; benchmarked by price bin and fee class
multiplier: 1 + {args.beta:g} * clamp(score / {cap_c:.3f} c, -1, 1) * n / (n + {k_shrink:,.0f})

Repeatability, same makers, Spearman (RULE = the score above):
{tbl.round(3).to_string(index=False)}

Spearman with the price level of the maker's fills ({pn['n_makers']:,} makers):
  counterparty win rate {pn['raw_cp_win_rate']:+.3f}; win rate minus price {pn['win_rate_minus_price']:+.3f}; adverse move unclipped {pn['adverse_move_60s_unclipped']:+.3f};
  adverse move clipped, not benchmarked {pn['adverse_move_60s_clip2_not_benchmarked']:+.3f}; RULE {pn[RULE]:+.3f}

Usable score (>= {args.min_fills} matched fills): {sd['n_usable']:,} makers, {sd['usable_share_of_rebate_base_pct']:.1f}% of the rebate base, {sd['usable_share_of_maker_volume_pct']:.1f}% of maker volume
Makers more picked off than peers at the same price: {rule['n_more_picked_off_than_peers']:,}; share of pool {rule['share_today_more_picked_off_pct']:.1f}% today -> {rule['share_new_more_picked_off_pct']:.1f}%
Makers less picked off than peers: {rule['n_less']:,}; share {rule['share_today_less_picked_off_pct']:.1f}% -> {rule['share_new_less_picked_off_pct']:.1f}%; no usable score: {rule['share_today_no_usable_score_pct']:.1f}% -> {rule['share_new_no_usable_score_pct']:.1f}%
Pool moved: {rule['pool_moved_pct']:.1f}%
Makers net picked off in absolute terms (60 s, unclipped): {rule['n_net_picked_off_absolute']:,}; share {rule['share_today_net_picked_off_absolute_pct']:.1f}% -> {rule['share_new_net_picked_off_absolute_pct']:.1f}%;
  adverse move against them ${rule['net_picked_off_adverse_usdc']:,.0f}; change in their rebate ${rule['net_picked_off_rebate_change_usdc']:+,.0f}
RQ2 correctors: share {cr.get('share_today_pct', float('nan')):.1f}% -> {cr.get('share_repaired_pct', float('nan')):.1f}%; score {cr.get('rule_score_cents_correctors', float('nan')):+.3f} c vs {cr.get('rule_score_cents_others', float('nan')):+.3f} c for other makers
Mid-tier makers (${mt['p50_usdc']:,.0f}-${mt['p95_usdc']:,.0f}): average rebate ${mt['avg_rebate_today']:.2f} -> ${mt['avg_rebate_repaired']:.2f}; {mt['n_with_usable_score']:,} of {mt['n']:,} have a usable score

Live test (score and benchmark from the first half, paid on second-half fees), second-half outcomes:
  raised  ({lt['raised']['n_makers']:,} makers): score {lt['raised']['h2_rule_score_cents']:+.3f} c, unclipped adverse move {lt['raised']['h2_adverse_60s_unclipped_cents_per_share']:+.3f} c/share, loss to resolution {lt['raised']['h2_loss_to_resolution_per_100usd']:+.2f} per $100
  lowered ({lt['lowered']['n_makers']:,} makers): score {lt['lowered']['h2_rule_score_cents']:+.3f} c, unclipped adverse move {lt['lowered']['h2_adverse_60s_unclipped_cents_per_share']:+.3f} c/share, loss to resolution {lt['lowered']['h2_loss_to_resolution_per_100usd']:+.2f} per $100
  rank correlation of first-half and second-half score: {lt['spearman_h1_score_h2_score']:.3f} ({lt['n_both']:,} makers)

Self-matched trades: a fill returns at most {sm['max_rebate_per_usdc_of_fee_paid_bound']:.2f} of the fee it paid (observed maximum {sm['max_rebate_per_usdc_of_fee_observed']:.2f});
  raising one's own score costs at least {sm['raising_own_score']['min_cost_over_gain']:.2f}x what it gains in the worst price cell (by clip at this tilt and cap: {', '.join(f"{k[5:]} {v:.2f}x" for k, v in sm['raising_own_score']['by_clip'].items())})
  tilt selection: {'; '.join(f"beta {r['beta']:g}: {r['worst_case_cost_over_gain']:.2f}x" for r in beta_tbl)}
  quoting worse on purpose loses at least {rep['quoting_worse_on_purpose']['loss_over_gain_at_least']:.1f}x what the higher score returns
""")
    Path(args.json).write_text(json.dumps(rep, indent=1, default=float))
    print("\n" + (out / "asar_repaired_summary.txt").read_text())
    print(f"wrote {args.json} and {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
