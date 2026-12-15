#!/usr/bin/env python
"""Statistics that are plain aggregations of intermediate files written by earlier scripts.

Each block reads files produced by the scripts named in its comment and adds one entry to
docs/text_statistics.json. Nothing here touches the raw trade records. A block whose inputs are
absent is recorded as missing and the others still run.

    systemd-run --user --scope -p MemoryMax=6G .venv/bin/python scripts/67_text_statistics.py

Blocks
  fee_status_at_migration   markets of multi-outcome families traded on both exchanges, by fee status on each
  v1_fee_share_2026         share of V1 family trading that carried a fee, by part of early 2026
  slope_by_subperiod        slope of log correction time on log family volume, by calendar sub-period
  sports_rate_by_day        charged fee per unit of p(1-p)s in sports markets around 10 July 2026
  calibration_week_markets  Brier decomposition one day before the close, markets open at least 7 days
  maker_rebate_correctors   how the modeled maker rebate is spread over the accounts that close episodes
  corrector_overlap         accounts that close episodes on both exchanges
  correctors_by_role        profit before fees, volume and fees of those accounts as takers and as makers
  episode_frequency         closed episodes per day and per active family-day, by category
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from intellifi import config as _cfg  # noqa: E402
from intellifi import fee_calibration as fc  # noqa: E402

PQ = _cfg.PARQUET_DIR
EX = PQ.parent / "export"
V1_FILLS = PQ / "negrisk_v1" / "fills.parquet"          # scripts/46 --source v1
V2_FILLS = PQ / "negrisk_v2" / "fills.parquet"          # scripts/46
ASAR = PQ / "asar"                                      # scripts/58, 62, 65

JAN1, MAR1, MAR6, MAR30 = 1767225600, 1772323200, 1772755200, 1774828800   # 2026, UTC
DAY_10_JUL = 20644                                      # days since 1970-01-01


def fee_status_at_migration(con) -> dict:
    con.execute(f"""CREATE OR REPLACE TEMP TABLE a AS SELECT condition_id, any_value("family") AS fam,
          count(*) FILTER (ts >= {MAR30}) AS n_post, coalesce(sum(fee) FILTER (ts >= {JAN1}), 0) AS fee_2026
       FROM '{V1_FILLS}' WHERE price > 0 AND price < 1 GROUP BY 1""")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE b AS SELECT condition_id, any_value("family") AS fam, count(*) AS n,
          count(*) FILTER (fee_raw > 0) AS n_fee, sum(fee_raw)/1e6 AS fee
       FROM '{V2_FILLS}' WHERE is_taker_order AND price > 0 AND price < 1 GROUP BY 1""")
    r = con.execute("""SELECT count(*) AS in_both,
         count(*) FILTER (a.fee_2026 = 0 AND b.fee > 0) AS no_fee_on_v1_fee_on_v2,
         count(*) FILTER (a.fee_2026 = 0 AND b.fee > 0 AND a.n_post > 0) AS same_and_traded_on_v1_after_30_march,
         count(*) FILTER (a.fee_2026 > 0 AND b.fee > 0) AS fee_on_both,
         count(*) FILTER (a.fee_2026 = 0 AND b.fee = 0) AS fee_on_neither,
         count(*) FILTER (a.fee_2026 > 0 AND b.fee = 0) AS fee_on_v1_only
       FROM a JOIN b USING (condition_id)""").df().iloc[0]
    s = con.execute("""SELECT sum(a.n_post) AS v1_trades_after_30_march, sum(b.n) AS v2_taker_orders,
         sum(b.n_fee) AS v2_taker_orders_with_fee, sum(b.fee) AS v2_fees, count(DISTINCT a.fam) AS families
       FROM a JOIN b USING (condition_id) WHERE a.fee_2026 = 0 AND b.fee > 0 AND a.n_post > 0""").df().iloc[0]
    return {"markets_v1": int(con.execute("SELECT count(*) FROM a").fetchone()[0]),
            "markets_v2": int(con.execute("SELECT count(*) FROM b").fetchone()[0]),
            **{k: int(v) for k, v in r.items()},
            "switching_markets": {k: float(v) for k, v in s.items()}}


def v1_fee_share_2026(con) -> dict:
    d = con.execute(f"""SELECT CASE WHEN ts < {MAR1} THEN '2026-01-01 to 2026-02-28' WHEN ts < {MAR6} THEN '2026-03-01 to 2026-03-05'
             WHEN ts < {MAR30} THEN '2026-03-06 to 2026-03-29' ELSE '2026-03-30 to 2026-04-28' END AS period,
         count(*) AS fills, sum(usdc) AS usdc, 100.0 * count(*) FILTER (fee > 0) / count(*) AS pct_fills_with_fee,
         100.0 * coalesce(sum(usdc) FILTER (fee > 0), 0) / sum(usdc) AS pct_volume_with_fee,
         count(DISTINCT condition_id) AS markets, count(DISTINCT condition_id) FILTER (fee > 0) AS markets_with_fee
       FROM '{V1_FILLS}' WHERE ts >= {JAN1} AND price > 0 AND price < 1 GROUP BY 1 ORDER BY 1""").df()
    return {r.period: {"fills": int(r.fills), "usdc": float(r.usdc), "pct_fills_with_fee": round(float(r.pct_fills_with_fee), 2),
                       "pct_volume_with_fee": round(float(r.pct_volume_with_fee), 2), "markets": int(r.markets),
                       "markets_with_fee": int(r.markets_with_fee)} for r in d.itertuples()}


def _slope(g: pd.DataFrame) -> dict:
    import statsmodels.formula.api as smf
    g = g[(g.vol > 0) & (g.peak > 0)].copy()
    g["logdur"] = np.log10(g.duration.clip(lower=1) + 1)
    g["logvol"] = np.log10(g.vol.clip(lower=1))
    g["logpeak"] = np.log10(g.peak.clip(lower=1e-6))
    m = smf.ols("logdur ~ logvol + logpeak + n_cand", data=g).fit(cov_type="cluster", cov_kwds={"groups": g.fid})
    return {"beta_logvol": round(float(m.params["logvol"]), 3), "se_clustered": round(float(m.bse["logvol"]), 3), "n": int(len(g))}


def slope_by_subperiod(con) -> dict:
    cuts = {"p1": [("2024 H1", "2024-01-01", "2024-07-01"), ("2024 H2", "2024-07-01", "2025-01-01"),
                   ("2025 H1", "2025-01-01", "2025-07-01"), ("2025 Q3", "2025-07-01", "2025-10-01"),
                   ("2025 Q4", "2025-10-01", "2026-01-01"), ("2026 Jan-Feb", "2026-01-01", "2026-03-01")],
            "p2": [("2026-03-01 to 03-29", "2026-03-01", "2026-03-30"), ("2026-03-30 to 04-28", "2026-03-30", "2026-05-01")],
            "v2": [("2026 May", "2026-04-28", "2026-06-01"), ("2026 June", "2026-06-01", "2026-07-01"),
                   ("2026 July", "2026-07-01", "2026-08-01"), ("2026 August", "2026-08-01", "2026-09-01")]}
    out = {}
    for tag, parts in cuts.items():                       # scripts/51 --source v1 --period p1|p2, --source v2
        e = pd.read_parquet(EX / f"episode_dynamics_{tag}_episodes.parquet")
        d = pd.to_datetime(e.start, unit="s")
        out[tag] = {"whole": _slope(e), **{lab: _slope(e[(d >= lo) & (d < hi)]) for lab, lo, hi in parts}}
    return out


def sports_rate_by_day(con) -> dict:
    d = con.execute(f"""SELECT day_idx, sum(fee) AS fee, sum(wv_all) AS wv, sum(usdc) AS usdc
       FROM read_parquet('{ASAR}/s9_takerday_fee/*.parquet') WHERE cls = 'sports'
         AND day_idx BETWEEN {DAY_10_JUL - 21} AND {DAY_10_JUL + 20} GROUP BY 1 ORDER BY 1""").df()   # scripts/65
    d["rate_pct"] = 100 * d.fee / d.wv
    before, after = d[d.day_idx < DAY_10_JUL], d[d.day_idx >= DAY_10_JUL]
    return {"fee_per_p1mp_shares_pct_21_days_before": round(float(100 * before.fee.sum() / before.wv.sum()), 3),
            "fee_per_p1mp_shares_pct_21_days_from_10_july": round(float(100 * after.fee.sum() / after.wv.sum()), 3),
            "daily_rate_pct": {str(pd.Timestamp(int(r.day_idx) * 86400, unit="s").date()): round(float(r.rate_pct), 3)
                               for r in d[(d.day_idx >= DAY_10_JUL - 4) & (d.day_idx <= DAY_10_JUL + 3)].itertuples()}}


def calibration_week_markets(con) -> dict:
    v2 = pd.read_parquet(EX / "price_series_rq1.parquet", columns=["realized_y0", "p_1d", "lifespan_days"])   # scripts/48
    v1 = pd.read_parquet(EX / "price_series_v1.parquet", columns=["realized_y0", "p_1d", "lifespan_days", "anchor_source"])
    a = v1[(v1.lifespan_days >= 7) & (v1.anchor_source == "resolved_at")].dropna(subset=["p_1d"])
    b = v2[v2.lifespan_days >= 7].dropna(subset=["p_1d"])
    clean = lambda d: {k: (float(v) if not isinstance(v, int) else v) for k, v in d.items()}   # noqa: E731
    return {"v1": clean(fc.brier_decomposition(a, "p_1d")), "v2": clean(fc.brier_decomposition(b, "p_1d"))}


def maker_rebate_correctors(con) -> dict:
    S = f"{ASAR}/s8_makerday_fee/*.parquet"                # scripts/62: per-maker daily pools
    pk, nr, fg = con.execute(f"SELECT sum(rebate_pool_known), sum(fee_gen_norho), sum(fee_gen) FROM read_parquet('{S}')").fetchone()
    rho_d = pk / (fg - nr)                                 # pool share applied where the venue publishes none
    df = con.execute(f"""
      WITH m AS (SELECT lower(wallet) AS w, sum(rebate_pool_known) + {rho_d} * sum(fee_gen_norho) AS reb
                 FROM read_parquet('{S}') GROUP BY 1),
           k AS (SELECT lower(wallet) AS w, taker_fees, taker_vol, maker_vol FROM '{EX}/rq2_v2_rebates.parquet')   -- scripts/50
      SELECT k.w, k.taker_fees, k.taker_vol, k.maker_vol, coalesce(m.reb, 0) AS reb FROM k LEFT JOIN m USING (w)""").df()
    p = df[df.taker_fees > 0]
    r = p.reb / p.taker_fees
    top = df.sort_values("reb", ascending=False).head(100)
    rest = df.drop(top.index)
    share = (df.taker_vol / (df.taker_vol + df.maker_vol)).dropna()
    return {"correctors": int(len(df)), "pool_all_makers": float(pk + rho_d * nr),
            "rebate_to_correctors": float(df.reb.sum()), "their_taker_fees": float(df.taker_fees.sum()),
            "rebate_pct_of_their_fees": round(float(100 * df.reb.sum() / df.taker_fees.sum()), 2),
            "pct_with_no_rebate": round(float(100 * (df.reb <= 0).mean()), 1),
            "median_rebate_pct_of_own_fees": round(float(100 * r.median()), 2),
            "top100_share_of_their_rebate_pct": round(float(100 * top.reb.sum() / df.reb.sum()), 1),
            "others_n": int(len(rest)), "others_rebate_pct_of_their_fees": round(float(100 * rest.reb.sum() / rest.taker_fees.sum()), 1),
            "median_taker_share_of_own_volume_pct": round(float(100 * share.median()), 1)}


def corrector_overlap(con) -> dict:
    v1 = con.execute(f"SELECT lower(wallet) AS w, ep_wins FROM '{EX}/rq2_v1_wallets.parquet'").df()   # scripts/47 --source v1
    v2 = con.execute(f"SELECT lower(wallet) AS w, ep_wins FROM '{EX}/rq2_v2_wallets.parquet'").df()   # scripts/47
    c1, c2 = v1[v1.ep_wins > 0], v2[v2.ep_wins > 0]
    both = c2.merge(c1, on="w", suffixes=("_2", "_1"))
    return {"v2_correctors": int(len(c2)), "v1_correctors": int(len(c1)), "in_both": int(len(both)),
            "pct_of_v2_correctors": round(100 * len(both) / len(c2), 1),
            "pct_of_v2_episodes_they_close": round(float(100 * both.ep_wins_2.sum() / c2.ep_wins.sum()), 1),
            "pct_of_v1_episodes_they_closed": round(float(100 * both.ep_wins_1.sum() / c1.ep_wins.sum()), 1)}


def correctors_by_role(con) -> dict:
    S = f"{ASAR}/s1_wallet/*.parquet"                      # scripts/58
    q = """SELECT s.is_tk, count(DISTINCT s.wallet) AS n, sum(s.usdc) AS usdc, sum(s.own_pnl) AS pnl_before_fees, sum(s.fee_paid) AS fees
           FROM read_parquet('{S}') s {join} GROUP BY 1 ORDER BY 1"""
    k = f"JOIN (SELECT lower(wallet) AS w FROM '{EX}/rq2_v2_rebates.parquet') k ON lower(s.wallet) = k.w"
    row = lambda r: {"accounts": int(r.n), "usdc": float(r.usdc), "pnl_before_fees": float(r.pnl_before_fees), "fees": float(r.fees)}   # noqa: E731
    out = {}
    for name, join in (("correctors", k), ("all_accounts", "")):
        d = con.execute(q.format(S=S, join=join)).df()
        out[name] = {("as_takers" if r.is_tk else "as_makers"): row(r) for r in d.itertuples()}
    return out


def episode_frequency(con) -> dict:
    out = {}
    for e in ("v1", "v2"):                                 # scripts/51
        p = EX / f"episode_dynamics_{e}.json"
        d = json.loads((p if p.exists() else ROOT / "docs" / p.name).read_text())
        c = d["composition"]
        bc = c["by_category"]
        fd = sum(v["active_family_days"] for v in bc.values())
        ep = sum(v["episodes"] for v in bc.values())
        out[e] = {"closed_episodes_per_day": round(d["n_closed"] / d["span_days"], 1),
                  "active_families_per_day": c["active_families_per_day_mean"],
                  "episodes_per_active_family_day": c["episodes_per_active_family_day"],
                  "by_category": {k: {"pct_of_active_family_days": round(100 * v["active_family_days"] / fd, 1),
                                      "pct_of_episodes": round(100 * v["episodes"] / ep, 1),
                                      "episodes_per_active_family_day": v["episodes_per_active_family_day"]}
                                  for k, v in sorted(bc.items(), key=lambda kv: -kv[1]["active_family_days"])[:6]}}
    out["active_families_per_day_ratio"] = round(out["v2"]["active_families_per_day"] / out["v1"]["active_families_per_day"], 2)
    return out


def _sig(x, n: int = 10):
    """Keep n significant digits: sums computed in parallel differ in their last digits from run to run."""
    if isinstance(x, dict):
        return {k: _sig(v, n) for k, v in x.items()}
    if isinstance(x, list):
        return [_sig(v, n) for v in x]
    if isinstance(x, float) and x != 0 and np.isfinite(x):
        return float(f"{x:.{n}g}")
    return x


BLOCKS = [fee_status_at_migration, v1_fee_share_2026, slope_by_subperiod, sports_rate_by_day, calibration_week_markets,
          maker_rebate_correctors, corrector_overlap, correctors_by_role, episode_frequency]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=str(ROOT / "docs" / "text_statistics.json"))
    ap.add_argument("--only", nargs="*", help="run only these blocks and keep the other entries of an existing output")
    ap.add_argument("--memory-limit", default="3GB")
    a = ap.parse_args()
    con = duckdb.connect()
    con.execute(f"PRAGMA memory_limit='{a.memory_limit}'")
    con.execute("PRAGMA threads=4")
    out_path = Path(a.out)
    res = json.loads(out_path.read_text()) if (a.only and out_path.exists()) else {}
    for f in BLOCKS:
        if a.only and f.__name__ not in a.only:
            continue
        t0 = time.time()
        try:
            res[f.__name__] = f(con)
        except (FileNotFoundError, duckdb.IOException) as e:
            res[f.__name__] = {"missing_input": str(e).split("\n")[0][:200].replace(str(ROOT) + "/", "")}
        print(f"{f.__name__}: {time.time() - t0:.0f}s", flush=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(_sig(res), indent=1) + "\n")
    print("wrote", out_path.relative_to(ROOT) if out_path.is_relative_to(ROOT) else out_path)


if __name__ == "__main__":
    main()
