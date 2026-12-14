"""Maker rebate accounting for the RQ2 price-correctors (the fee's return side).

Per DATA_DICTIONARY §10.3 the daily per-market rebate pool is `ρ·(taker fees)` and a maker's rebate
is its `fee_equivalent = feeRate·p·(1−p)·s` share of the pool. Because every fill's maker
fee_equivalent sums to its taker fee, the pool denominator cancels and a maker's rebate reduces to
**`rebate = ρ · Σ(feeRate·p·(1−p)·s)` over its maker fills** — computable per wallet from the trade
record (modeled, not the on-chain payout; bounded hard by "rebate ≤ the whole pool ≈ ρ̄·total fees").
`feeRate`/`ρ` are per category (§10.2). See `docs/FEE_EFFECTS.md`.
"""
from __future__ import annotations

import pandas as pd

from . import config as _cfg

# category (clob primary tag) -> taker feeRate, rebate share rho  (DATA_DICTIONARY §10.2/10.3)
_FEERATE = ("CASE WHEN lower(tags[1])='crypto' THEN 0.07 WHEN lower(tags[1])='sports' THEN 0.05 "
            "WHEN lower(tags[1]) IN ('finance','politics','tech','mentions') THEN 0.04 "
            "WHEN lower(tags[1]) IN ('geopolitics','world') THEN 0.0 ELSE 0.05 END")
_RHO = ("CASE WHEN lower(tags[1]) IN ('crypto','sports') THEN 0.20 "
        "WHEN lower(tags[1]) IN ('geopolitics','world') THEN 0.0 ELSE 0.25 END")

# The static map gives sports a rebate share of 0.20. The venue changelog dates it instead (entry of 10 Jul 2026, the
# day the sports feeRate rose from 0.03 to 0.05): 25% of collected taker fees until 9 Jul 2026, 15% from 10 Jul 2026.
# Pools computed on the fees actually charged use the dated share (`pool_share_sql`); the published-rate model above
# keeps the static map. That the share was 25% back to the start of the sample assumes no earlier unlogged change.
SPORTS_CLASS = (0.05, 0.20)            # (feeRate, rho) of sports in the two maps; no other class has both values
SPORTS_SHARE_CHANGE_DAY = 20644        # 2026-07-10, in days since 1970-01-01 UTC
SPORTS_SHARE_BEFORE, SPORTS_SHARE_AFTER = 0.25, 0.15


def pool_share_sql(fee_rate: str, rho: str, day_idx: str) -> str:
    """SQL for the share of a market-day's charged fees that formed its rebate pool: the class share of the static
    map, except for sports, whose share is dated. NULL where the class is unknown."""
    return (f"CASE WHEN {fee_rate} = {SPORTS_CLASS[0]} AND {rho} = {SPORTS_CLASS[1]} THEN "
            f"(CASE WHEN {day_idx} < {SPORTS_SHARE_CHANGE_DAY} THEN {SPORTS_SHARE_BEFORE} ELSE {SPORTS_SHARE_AFTER} END) "
            f"ELSE {rho} END")


def compute(con, correctors_path: str, out_path: str) -> dict:
    """Per-corrector taker fees (paid) and modeled maker rebate (received), deduped. Writes a
    per-wallet parquet and returns the group summary + the hard pool bound."""
    tape = str(_cfg.PARQUET_DIR / "tape_v2" / "**" / "part.parquet")
    clob = str(_cfg.PARQUET_DIR / "clob_markets" / "tokens.parquet")
    con.execute(f"CREATE OR REPLACE TABLE corr AS SELECT lower(wallet) wallet FROM '{correctors_path}'")
    con.execute(f"""CREATE OR REPLACE TABLE tfr AS
      SELECT token_id, {_FEERATE} feeRate, {_RHO} rho FROM '{clob}'
      WHERE token_id IS NOT NULL AND token_id<>''""")
    # correctors' own fills (filter first keeps this small), then dedup in a SEPARATE step so the
    # window can spill the materialized table (one combined join+window query OOMs).
    con.execute(f"""CREATE OR REPLACE TABLE f AS
      SELECT lower(t.maker) wallet, t.is_taker_order, t.token_id, t.price, t.shares, t.fee_raw,
             t.tx_hash, t.evt_index, t.block_number
      FROM read_parquet('{tape}') t JOIN corr ON lower(t.maker)=corr.wallet
      WHERE t.exchange IN ('v2_a','v2_b') AND t.event='OrderFilled' AND t.price>0 AND t.price<1""")
    con.execute("""CREATE OR REPLACE TABLE fd AS
      SELECT wallet, is_taker_order, token_id, price, shares, fee_raw FROM f
      QUALIFY row_number() OVER (PARTITION BY tx_hash, evt_index ORDER BY block_number)=1""")
    con.execute("DROP TABLE f")
    con.execute("""CREATE OR REPLACE TABLE perw AS
      SELECT wallet,
        sum(CASE WHEN is_taker_order THEN fee_raw/1e6 ELSE 0 END) taker_fees,
        sum(CASE WHEN is_taker_order THEN price*shares ELSE 0 END) taker_vol,
        sum(CASE WHEN NOT is_taker_order THEN price*shares ELSE 0 END) maker_vol,
        sum(CASE WHEN NOT is_taker_order THEN feeRate*price*(1-price)*shares ELSE 0 END) maker_fee_equiv,
        sum(CASE WHEN NOT is_taker_order THEN rho*feeRate*price*(1-price)*shares ELSE 0 END) rebate
      FROM (SELECT fd.*, tfr.feeRate, tfr.rho FROM fd LEFT JOIN tfr USING(token_id))
      GROUP BY wallet""")
    con.execute(f"COPY perw TO '{out_path}' (FORMAT parquet)")
    s = con.execute("""SELECT count(*) n, sum(taker_fees) taker_fees, sum(rebate) rebate,
        sum(maker_fee_equiv) maker_fee_equiv, avg((maker_vol>0)::INT) frac_make FROM perw""").df().iloc[0]
    # hard upper bound: correctors' rebate <= whole pool <= rho_max * total platform taker fees
    return {"n_correctors": int(s.n), "taker_fees_musd": round(s.taker_fees / 1e6, 1),
            "rebate_musd": round(s.rebate / 1e6, 1),
            "rebate_as_frac_of_their_fees": round(s.rebate / s.taker_fees, 3),
            "frac_also_make": round(float(s.frac_make), 2),
            "note": "modeled (DATA_DICTIONARY §10.3), not on-chain; rebate <= whole pool ~= 0.22*total_fees"}


# --- volume-tier rule (replay) ------------------------------------------------------------------------------------
# docs.polymarket.com/programs/maker-rebates as read on 2026-12-10: a maker receives a percentage of the taker
# fees generated by its own eligible fills; the percentage is set by its 30-day weighted maker volume
# wV = shares * p * (1 - p) and updates daily; payouts are daily with a 1 USD minimum; no category multipliers; fills
# in markets with a 0% taker fee earn no weighted volume and no rebate. The venue changelog dates the change:
# "Effective November 20, 2026 at 23:59 UTC", volume tiers replace the daily market-wide pools.
TIERS = ((200_000.0, 0.03), (1_000_000.0, 0.07), (4_000_000.0, 0.10), (10_000_000.0, 0.15))
TIER_WINDOW_DAYS = 30
MIN_DAILY_PAYOUT = 1.0


def tier_rate(wv30: float) -> float:
    """Rebate percentage for a trailing 30-day weighted maker volume."""
    rate = 0.0
    for floor_, r in TIERS:
        if wv30 >= floor_:
            rate = r
    return rate


def tier_rate_sql(col: str) -> str:
    parts = " ".join(f"WHEN {col} >= {f:.1f} THEN {r}" for f, r in reversed(TIERS))
    return f"CAST(CASE {parts} ELSE 0.0 END AS DOUBLE)"


def padding_breakeven(fee_ratio: float = 1.0) -> list[dict]:
    """How far below a tier floor self-matched volume still pays for itself.

    A maker with real trailing volume V = floor - gap can add `gap` of self-matched weighted volume per window. That
    costs the taker fee on it, net of the maker rebate it earns at the lower rate: phi_pad * gap * (1 - r0). It lifts
    the rate on the fees of the real flow from r0 to r1: (r1 - r0) * phi_real * V. Padding pays while
    gap / V < (r1 - r0) / ((1 - r0) * fee_ratio), with fee_ratio = phi_pad / phi_real (1 when the padding is done in
    markets with the same fee rate as the real flow, lower when cheaper-fee markets count toward the tier volume)."""
    out, prev = [], 0.0
    for floor_, r in TIERS:
        x = (r - prev) / ((1.0 - prev) * fee_ratio)
        out.append({"floor": floor_, "rate_below": prev, "rate_above": r, "max_gap_over_real_volume": x,
                    "max_shortfall_frac_of_floor": x / (1.0 + x)})
        prev = r
    return out


def apply_tiers(con, src: str = "md", dst: str = "t", window_days: int = TIER_WINDOW_DAYS,
                rho_default: float = 0.0, min_payout: float = MIN_DAILY_PAYOUT,
                vol_col: str = "wv_feeact", alt_col: str = "wv_all") -> None:
    """Table `src` (wallet, day_idx, wv_all, wv_feeact, fee_gen, pool_known, fee_norho, ...) -> table `dst` with the
    trailing weighted volume, the tier rate, and the rebate under both rules for every maker-day.

    `v30` is the weighted volume (`vol_col`: fills in fee-charging markets, as the rule states) of the `window_days`
    days before the day (a daily update can only use completed days); `v30_incl` includes the day itself and `v30_alt`
    uses `alt_col` (all fills) instead (sensitivity)."""
    W = int(window_days)
    con.execute(f"""CREATE OR REPLACE TEMP TABLE {dst} AS
        WITH a AS (
          SELECT *, pool_known + {rho_default} * fee_norho AS reb_pool,
                 COALESCE(sum({vol_col}) OVER w, 0) v30, COALESCE(sum({alt_col}) OVER w, 0) v30_alt,
                 COALESCE(sum({vol_col}) OVER w0, 0) v30_incl
          FROM {src}
          WINDOW w AS (PARTITION BY wallet ORDER BY day_idx RANGE BETWEEN {W} PRECEDING AND 1 PRECEDING),
                 w0 AS (PARTITION BY wallet ORDER BY day_idx RANGE BETWEEN {W - 1} PRECEDING AND CURRENT ROW))
        SELECT *, {tier_rate_sql('v30')} rate, {tier_rate_sql('v30_alt')} rate_alt, {tier_rate_sql('v30_incl')} rate_incl,
               {tier_rate_sql('v30')} * fee_gen reb_tier,
               CASE WHEN {tier_rate_sql('v30')} * fee_gen >= {min_payout} THEN {tier_rate_sql('v30')} * fee_gen ELSE 0 END reb_tier_min,
               {tier_rate_sql('v30_alt')} * fee_gen reb_tier_alt, {tier_rate_sql('v30_incl')} * fee_gen reb_tier_incl
        FROM a""")


def _topshare(s: pd.Series, k: int) -> float:
    tot = float(s.sum())
    return float(100 * s.nlargest(k).sum() / tot) if tot > 0 else float("nan")


def _gini(x) -> float:
    import numpy as np
    v = np.sort(np.asarray(x, dtype=float))
    n, tot = len(v), v.sum()
    if n == 0 or tot <= 0:
        return float("nan")
    return float((2 * (np.arange(1, n + 1) * v).sum() / (n * tot)) - (n + 1) / n)


def pool_rule_figures(rep: dict) -> dict:
    """The figures of a `replay_tiers` report that depend on the pool rule's rebate shares."""
    T, W, C, R = rep["totals_main_window"], rep["totals_whole_sample_truncated_history"], rep["concentration"], rep["reach"]
    out = {"main_window": {"pool": T["pool"], "pool_pct_of_fees": T["pool_pct_of_fees"]},
           "whole_sample": {"pool": W["pool"], "pool_pct_of_fees": W["pool_pct_of_fees"]},
           "budget_cut_pct": rep["dollars"]["budget_cut_pct"],
           "top100_recipients_pool_pct": C["top100_pool_pct"],
           "pool_share_of_makers_paid_nothing_under_tier_pct": R["pool_share_of_those_makers_pct"],
           "size_groups": [{"group": g.get("group"), "pool_share_pct": g["pool_share_pct"],
                            "pool_pct_of_own_fees": g["pool_pct_of_own_fees"]} for g in rep["size_groups"]["table"]]}
    c = rep.get("rq2_correctors")
    if c:
        out["rq2_correctors"] = {"pool_usdc": c["pool_usdc"], "pool_share_pct": c["pool_share_pct"],
                                 "whole_sample_pool_usdc": c["whole_sample"]["pool_usdc"],
                                 "whole_sample_pool_share_pct": c["whole_sample"]["pool_share_pct"]}
    return out


def replay_tiers(con, store, out_dir, window_days: int = TIER_WINDOW_DAYS, pool_col: str = "rebate_pool_known") -> dict:
    """Apply the daily-pool rule of the sample and the volume-tier rule to the same fills and fees.

    Reads `<store>/s8_makerday_fee` and `s8_fee_totals` (scripts/62), `s6_makerday` (reconciliation),
    `data/export/rq2_v2_correctors.parquet` and the repaired-rule maker table if present. Writes a per-maker CSV and a
    text summary to `out_dir`; returns the report dict. The main window starts `window_days` after the first day of
    the tape, so that every tier is set on a complete trailing window. `pool_col` selects the pool of the daily-pool
    rule: `rebate_pool_known` (sports share dated) or `rebate_pool_known_static` (static class shares)."""
    import json
    from pathlib import Path

    import numpy as np

    store, out_dir = Path(store), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rep: dict = {"rule": {"tiers": [{"floor_weighted_volume": f, "rate": r} for f, r in TIERS],
                          "window_days": window_days, "min_daily_payout": MIN_DAILY_PAYOUT,
                          "source": "docs.polymarket.com/programs/maker-rebates, read 2026-12-10; change dated in the "
                                    "venue changelog, effective 2026-11-20 23:59 UTC"}}
    s8 = (store / "s8_makerday_fee" / "*.parquet").as_posix()
    con.execute(f"""CREATE OR REPLACE TEMP TABLE md AS
        SELECT wallet, day_idx, sum(n) n, sum(usdc) usdc, sum(shares) shares, sum(wv_all) wv_all,
               sum(wv_feeact) wv_feeact, COALESCE(sum(fee_equiv), 0) fee_equiv, COALESCE(sum(rebate_model), 0) rebate_model,
               COALESCE(sum(fee_gen), 0) fee_gen, sum({pool_col}) pool_known, sum(fee_gen_norho) fee_norho
        FROM read_parquet('{s8}') GROUP BY 1, 2""")

    # 1. reconciliation
    a = con.sql("""SELECT count(*) maker_days, count(DISTINCT wallet) makers, min(day_idx) d0, max(day_idx) d1, sum(n) n,
                          sum(usdc) usdc, sum(shares) shares, sum(fee_equiv) fee_equiv, sum(rebate_model) rebate_model,
                          sum(wv_all) wv_all, sum(wv_feeact) wv_feeact, sum(fee_gen) fee_gen, sum(pool_known) pool_known,
                          sum(fee_norho) fee_norho FROM md""").df().iloc[0]
    d0, d1 = int(a.d0), int(a.d1)
    rec = {"this_store": {k: float(a[k]) for k in a.index}}
    s6 = store / "s6_makerday"
    if s6.exists():
        b = con.sql(f"""SELECT count(DISTINCT wallet) makers, sum(n) n, sum(usdc) usdc, sum(shares) shares,
                               sum(fee_equiv) fee_equiv, sum(rebate_model) rebate_model
                        FROM read_parquet('{(s6 / '*.parquet').as_posix()}')""").df().iloc[0]
        rec["s6_makerday"] = {k: float(b[k]) for k in b.index}
        rec["matches_s6"] = bool(all(abs(float(a[k]) - float(b[k])) <= 1e-9 * max(1.0, abs(float(b[k]))) for k in b.index))
    ft = (store / "s8_fee_totals" / "*.parquet").as_posix()
    f = con.sql(f"""SELECT sum(fee_tk) fee_tk, sum(CASE WHEN has_makers THEN fee_tk END) fee_with_makers, sum(wv_tk) wv_tk,
                           sum(wv_mk) wv_mk, sum(n_tk) n_tk, sum(n_mk) n_mk FROM read_parquet('{ft}')""").df().iloc[0]
    rec["fees"] = {"taker_fees_charged": float(f.fee_tk), "attributed_to_makers": float(a.fee_gen),
                   "charged_in_market_days_with_makers": float(f.fee_with_makers),
                   "attributed_share_pct": float(100 * a.fee_gen / f.fee_tk),
                   "maker_over_taker_weighted_volume": float(f.wv_mk / f.wv_tk)}
    asar_json = Path(__file__).resolve().parents[2] / "docs" / "asar_rq3.json"
    if asar_json.exists():
        pools = json.loads(asar_json.read_text()).get("pools", {})
        rec["fees"]["taker_fees_in_asar_rq3_json"] = pools.get("actual_taker_fees")
        rec["pool_in_asar_rq3_json"] = pools.get("rebate_pool_actual_fees_x_rho")
    rates = con.sql(f"""SELECT feeRate modeled_rate, sum(fee_tk) fees, sum(wv_tk) wv,
                               sum(CASE WHEN rate_permille = 0 THEN wv_tk END) wv_fee_free
                        FROM read_parquet('{ft}') GROUP BY 1 ORDER BY 1""").df()
    rates["actual_rate"] = rates.fees / rates.wv
    rates["share_of_weighted_volume_fee_free_pct"] = 100 * rates.wv_fee_free.fillna(0) / rates.wv
    rec["actual_fee_rate_by_modeled_class"] = rates.drop(columns=["wv_fee_free"]).to_dict("records")
    rho_d = float(a.pool_known / (a.fee_gen - a.fee_norho))
    rec["pool_rule"] = {"rebate_share_where_category_known": rho_d,
                        "fees_with_unknown_category_pct": float(100 * a.fee_norho / a.fee_gen),
                        "pool_column": pool_col,
                        "sports_share": ({"before_change_day": SPORTS_SHARE_BEFORE, "from_change_day": SPORTS_SHARE_AFTER,
                                          "change_day": SPORTS_SHARE_CHANGE_DAY, "change_date": "2026-07-10"}
                                         if pool_col == "rebate_pool_known" else {"throughout": SPORTS_CLASS[1]}),
                        "note": "class shares of the static map, sports dated as in the venue changelog unless the "
                                "static column is selected; unknown-category fees get the average known rebate share"}
    rep["reconciliation"] = rec

    # 2. both rules for every maker-day
    apply_tiers(con, "md", "t", window_days, rho_d)
    m0 = d0 + window_days
    rep["windows"] = {"first_day": d0, "last_day": d1, "main_window_first_day": m0, "main_window_days": d1 - m0 + 1}

    def totals(where: str) -> dict:
        r = con.sql(f"""SELECT sum(fee_gen) fees, sum(reb_pool) pool, sum(reb_tier) tier, sum(reb_tier_min) tier_min,
                               sum(reb_tier_alt) tier_all_markets_volume, sum(reb_tier_incl) tier_incl_today,
                               count(DISTINCT wallet) makers, count(*) maker_days FROM t WHERE {where}""").df().iloc[0]
        d = {k: float(r[k]) for k in r.index}
        d.update(pool_pct_of_fees=100 * d["pool"] / d["fees"], tier_pct_of_fees=100 * d["tier"] / d["fees"],
                 tier_min_pct_of_fees=100 * d["tier_min"] / d["fees"])
        return d

    rep["totals_main_window"] = totals(f"day_idx >= {m0}")
    rep["totals_whole_sample_truncated_history"] = totals("TRUE")

    # 3. per maker, main window; size groups from whole-sample maker volume
    pm = con.sql(f"""
        WITH v AS (SELECT wallet, sum(usdc) vol_all FROM md GROUP BY 1),
             q AS (SELECT quantile_cont(vol_all, 0.5) p50, quantile_cont(vol_all, 0.95) p95, quantile_cont(vol_all, 0.99) p99 FROM v)
        SELECT t.wallet, any_value(v.vol_all) vol_all, sum(t.n) n, sum(t.usdc) usdc, sum(t.fee_gen) fees,
               sum(t.reb_pool) pool, sum(t.reb_tier) tier, sum(t.reb_tier_min) tier_min, max(t.rate) max_rate,
               max(t.v30) max_v30, count(*) active_days, sum(CASE WHEN t.rate > 0 THEN 1 ELSE 0 END) days_in_a_tier,
               any_value(q.p50) p50, any_value(q.p95) p95, any_value(q.p99) p99
        FROM t JOIN v USING (wallet) CROSS JOIN q WHERE t.day_idx >= {m0} GROUP BY 1""").df()
    p50, p95, p99 = float(pm.p50.iloc[0]), float(pm.p95.iloc[0]), float(pm.p99.iloc[0])
    pm = pm.drop(columns=["p50", "p95", "p99"])
    rank = pm.vol_all.rank(ascending=False, method="first")
    pm["group"] = np.select([rank <= 100, pm.vol_all >= p99, pm.vol_all >= p95, pm.vol_all >= p50],
                            ["1 top 100", "2 rest of top 1%", "3 95th-99th percentile", "4 mid-size (50th-95th)"],
                            default="5 bottom half")
    T = rep["totals_main_window"]
    scale = T["pool"] / T["tier"]
    pm["tier_same_budget"] = pm.tier * scale
    rep["size_groups"] = {"cutoffs_usdc_whole_sample": {"p50": p50, "p95": p95, "p99": p99},
                          "note": "groups by whole-sample maker volume; top 100 are the 100 largest active in the main window"}
    g = pm.groupby("group").agg(makers=("wallet", "size"), volume=("usdc", "sum"), fees=("fees", "sum"),
                                pool=("pool", "sum"), tier=("tier", "sum"), tier_min=("tier_min", "sum"),
                                paid_pool=("pool", lambda s: int((s > 0).sum())),
                                paid_pool_1usd=("pool", lambda s: int((s >= 1).sum())),
                                paid_tier=("tier", lambda s: int((s > 0).sum()))).reset_index()
    g["pool_share_pct"] = 100 * g.pool / g.pool.sum()
    g["tier_share_pct"] = 100 * g.tier / g.tier.sum()
    g["fee_share_pct"] = 100 * g.fees / g.fees.sum()
    g["pool_per_maker"] = g.pool / g.makers
    g["tier_per_maker"] = g.tier / g.makers
    g["pool_pct_of_own_fees"] = 100 * g.pool / g.fees
    g["tier_pct_of_own_fees"] = 100 * g.tier / g.fees
    rep["size_groups"]["table"] = g.to_dict("records")

    rep["reach"] = {
        "makers_active": int(len(pm)), "makers_with_fees": int((pm.fees > 0).sum()),
        "paid_under_pool": int((pm.pool > 0).sum()), "paid_at_least_1usd_under_pool": int((pm.pool >= 1).sum()),
        "paid_under_tier": int((pm.tier > 0).sum()), "paid_under_tier_with_daily_minimum": int((pm.tier_min > 0).sum()),
        "pool_dollars_to_makers_paid_nothing_under_tier": float(pm.pool[pm.tier <= 0].sum()),
        "pool_share_of_those_makers_pct": float(100 * pm.pool[pm.tier <= 0].sum() / pm.pool.sum()),
        "fees_generated_by_those_makers_pct": float(100 * pm.fees[pm.tier <= 0].sum() / pm.fees.sum()),
        "volume_of_those_makers_pct": float(100 * pm.usdc[pm.tier <= 0].sum() / pm.usdc.sum())}
    rep["concentration"] = {f"top{k}_{nm}_pct": _topshare(pm[c], k) for k in (10, 100, 1000)
                            for nm, c in (("fees", "fees"), ("pool", "pool"), ("tier", "tier"))}
    rep["concentration"].update(gini_pool=_gini(pm.pool[pm.fees > 0]), gini_tier=_gini(pm.tier[pm.fees > 0]),
                                gini_fees=_gini(pm.fees[pm.fees > 0]))
    rep["dollars"] = {
        "budget_cut_pct": float(100 * (1 - T["tier"] / T["pool"])),
        "makers_paid_less": int((pm.tier < pm.pool - 1e-9).sum()), "makers_paid_more": int((pm.tier > pm.pool + 1e-9).sum()),
        "same_budget_scale": float(scale),
        "same_budget_makers_gaining": int((pm.tier_same_budget > pm.pool + 1e-9).sum()),
        "same_budget_makers_losing": int((pm.tier_same_budget < pm.pool - 1e-9).sum()),
        "same_budget_dollars_moved": float((pm.tier_same_budget - pm.pool).clip(lower=0).sum()),
        "same_budget_dollars_moved_pct_of_pool": float(100 * (pm.tier_same_budget - pm.pool).clip(lower=0).sum() / pm.pool.sum())}

    by_tier = pm.groupby("max_rate").agg(makers=("wallet", "size"), volume=("usdc", "sum"), fees=("fees", "sum"),
                                         pool=("pool", "sum"), tier=("tier", "sum")).reset_index()
    by_tier["fee_share_pct"] = 100 * by_tier.fees / by_tier.fees.sum()
    rep["makers_by_highest_tier_reached"] = by_tier.to_dict("records")
    at_fill = con.sql(f"""SELECT rate, count(DISTINCT wallet) makers, count(*) maker_days, sum(fee_gen) fees, sum(reb_pool) pool,
                                 sum(reb_tier) tier FROM t WHERE day_idx >= {m0} GROUP BY 1 ORDER BY 1""").df()
    at_fill["fee_share_pct"] = 100 * at_fill.fees / at_fill.fees.sum()
    rep["fees_by_tier_rate_at_the_time_of_the_fill"] = at_fill.to_dict("records")

    # 4. sensitivity of the tier total and reach to the volume definition and the timing of the update
    rep["sensitivity"] = {}
    for nm, col in (("tier_volume_counts_fee_free_markets_too", "reb_tier_alt"),
                    ("tier_window_includes_the_day_itself", "reb_tier_incl"), ("with_1usd_daily_minimum", "reb_tier_min")):
        r = con.sql(f"""SELECT sum(x) total, sum(CASE WHEN x > 0 THEN 1 ELSE 0 END) makers_paid
                        FROM (SELECT wallet, sum({col}) x FROM t WHERE day_idx >= {m0} GROUP BY 1)""").df().iloc[0]
        rep["sensitivity"][nm] = {"total": float(r.total), "makers_paid": int(r.makers_paid),
                                  "total_vs_main_pct": float(100 * r.total / T["tier"] - 100)}

    # 5. volume padding just below a tier floor
    pad = []
    for row in padding_breakeven():
        fl, band = row["floor"], row["max_shortfall_frac_of_floor"]
        r = con.sql(f"""SELECT count(*) maker_days, count(DISTINCT wallet) makers, COALESCE(sum(fee_gen), 0) fees_those_days,
                               COALESCE(sum(({row['rate_above']} - rate) * fee_gen), 0) rebate_gained_if_above
                        FROM t WHERE day_idx >= {m0} AND v30 >= {fl * (1 - band)} AND v30 < {fl}""").df().iloc[0]
        pad.append({**row, "maker_days_in_band": int(r.maker_days), "makers_in_band": int(r.makers),
                    "fees_generated_those_days": float(r.fees_those_days),
                    "rebate_gained_if_above_the_floor": float(r.rebate_gained_if_above)})
    rep["volume_padding"] = {"same_fee_rate": pad, "one_fifth_fee_rate": padding_breakeven(0.2),
                             "note": "band = shortfall below a tier floor at which self-matched volume costs less than "
                                     "the higher rate returns; wider if cheaper-fee markets count toward the tier volume"}

    # 6. the groups the other candidate rules aim at
    root = Path(__file__).resolve().parents[2]
    cp = root / "data" / "export" / "rq2_v2_correctors.parquet"
    if cp.exists():
        c = set(con.sql(f"SELECT DISTINCT lower(wallet) FROM read_parquet('{cp.as_posix()}')").df().iloc[:, 0])
        isc = pm.wallet.str.lower().isin(c)
        rep["rq2_correctors"] = {"n_active_as_makers": int(isc.sum()), "paid_under_pool": int((isc & (pm.pool > 0)).sum()),
                                 "paid_under_tier": int((isc & (pm.tier > 0)).sum()),
                                 "pool_usdc": float(pm.pool[isc].sum()), "tier_usdc": float(pm.tier[isc].sum()),
                                 "pool_share_pct": float(100 * pm.pool[isc].sum() / pm.pool.sum()),
                                 "tier_share_pct": float(100 * pm.tier[isc].sum() / pm.tier.sum()),
                                 "fee_share_pct": float(100 * pm.fees[isc].sum() / pm.fees.sum())}
        # whole sample, pool rule only (no trailing window needed): the rebate on the fees actually charged, and
        # the same quantity at one published rate per category (`compute`), which overstates it
        ws = con.sql("""SELECT lower(t.wallet) wallet, sum(t.reb_pool) pool, sum(t.fee_gen) fees, sum(m.rebate_model) model
                        FROM t JOIN md m ON m.wallet = t.wallet AND m.day_idx = t.day_idx GROUP BY 1""").df()
        isw = ws.wallet.isin(c)
        rep["rq2_correctors"]["whole_sample"] = {
            "n_with_maker_fills": int(isw.sum()), "pool_usdc": float(ws.pool[isw].sum()),
            "fees_generated_usdc": float(ws.fees[isw].sum()),
            "pool_share_pct": float(100 * ws.pool[isw].sum() / ws.pool.sum()),
            "pool_usdc_at_published_rates": float(ws.model[isw].sum()),
            "note": "pool_usdc applies the pool rule to fees charged; pool_usdc_at_published_rates applies one "
                    "published fee rate per category and overstates it"}
    rp = root / "data" / "export" / "asar_rq3" / "repaired" / "asar_repaired_makers.csv"
    if rp.exists():
        sc = pd.read_csv(rp, usecols=["wallet", "matched_fills", "score_cents"])
        j = pm.merge(sc, on="wallet", how="left")
        usable = j.matched_fills >= 1000
        rep["picked_off_makers"] = {}
        for nm, mask in (("more_picked_off_than_peers", usable & (j.score_cents > 0)),
                         ("less_picked_off_than_peers", usable & (j.score_cents <= 0)), ("no_usable_score", ~usable)):
            rep["picked_off_makers"][nm] = {"makers": int(mask.sum()), "paid_under_tier": int((mask & (j.tier > 0)).sum()),
                                            "pool_share_pct": float(100 * j.pool[mask].sum() / j.pool.sum()),
                                            "tier_share_pct": float(100 * j.tier[mask].sum() / j.tier.sum())}

    pm.sort_values("fees", ascending=False).to_csv(out_dir / "rebate_tier_replay_makers.csv", index=False)
    g.to_csv(out_dir / "rebate_tier_replay_groups.csv", index=False)
    return rep


# --- taker rebate tiers of the sample period (replay) --------------------------------------------------------------
# The venue's Taker Rebate Program went live on 28 May 2026 (docs.polymarket.com/programs/taker-rebates; one secondary
# source says 29 May). A taker receives a percentage of the taker fees it pays, set by its 30-day weighted taker
# volume; rebates are paid daily; a tier's rate applies only to later trades; trades in markets with a 0% taker fee earn
# no weighted volume and no rebate. The schedule below is the one in force until the change of 20 Nov 2026
# (docs.polymarket.com/programs/fee-and-rebate-changes-november-2026 removed the two lowest tiers and the category
# multipliers). Thresholds, rates and category weights of the old schedule are as printed by the venue's
# Chinese-language page docs.polymarket.com/cn/programs/taker-rebates, which on 2026-12-14 still showed the rules that
# preceded the change (seven levels from none to Obsidian; wV = trade size x (1 - entry price) x category weight x
# bonuses; geopolitics weight 0); three third-party articles dated 22 May, 2 Jun and 17 Nov 2026 print the same table.
# The official pages were read through search summaries, the host being unreachable from this network, and no
# Internet Archive copy of the taker page was read. The "bonuses" factor and the one-time level-up bonuses are not
# modeled.
TAKER_TIERS = ((2_000.0, 0.03), (20_000.0, 0.08), (200_000.0, 0.18), (1_000_000.0, 0.32),
               (4_000_000.0, 0.44), (10_000_000.0, 0.50))
TAKER_PROGRAM_START_DAY = 20601        # 2026-05-28, in days since 1970-01-01 UTC
# category multipliers on weighted volume before the November change; they equal the category fee rate over 3%
TAKER_MULT = {"sports": 1.0, "c4": 1.3, "c5": 1.7, "crypto": 2.3}
TAKER_LEVEL_UP_BONUS = {2_000.0: 10.0, 20_000.0: 50.0}   # one-time bonuses listed by some secondary sources


def taker_tier_rate(wv30: float) -> float:
    """Taker rebate percentage for a trailing 30-day weighted taker volume (schedule of 28 May - 20 Nov 2026)."""
    rate = 0.0
    for floor_, r in TAKER_TIERS:
        if wv30 >= floor_:
            rate = r
    return rate


def taker_tier_rate_sql(col: str) -> str:
    parts = " ".join(f"WHEN {col} >= {f:.1f} THEN {r}" for f, r in reversed(TAKER_TIERS))
    return f"CAST(CASE {parts} ELSE 0.0 END AS DOUBLE)"


def taker_class_sql(fee_rate: str, rho: str) -> str:
    """Category class of a token from the static map: sports, crypto, the 4% and 5% classes, exempt, unknown."""
    return (f"CASE WHEN {fee_rate} IS NULL THEN 'unknown' WHEN {fee_rate} = 0.07 THEN 'crypto' "
            f"WHEN {fee_rate} = {SPORTS_CLASS[0]} AND {rho} = {SPORTS_CLASS[1]} THEN 'sports' "
            f"WHEN {fee_rate} = 0.04 THEN 'c4' WHEN {fee_rate} = 0.0 THEN 'exempt' ELSE 'c5' END")


def apply_taker_tiers(con, src: str = "td", dst: str = "tt", vol_col: str = "wvw", window_days: int = TIER_WINDOW_DAYS,
                      include_today: bool = False, history_from: int | None = None,
                      start_day: int = TAKER_PROGRAM_START_DAY) -> None:
    """Table `src` (wallet, day_idx, fee, <vol_col>, ...) -> table `dst` with the trailing weighted volume `v30`, the
    tier `rate` and the `rebate` = rate x fees paid that day, for days from `start_day`.

    The window is the `window_days` days before the day (`include_today` adds the day itself). `history_from` drops
    volume traded before that day from the window (the case in which tiers start from zero at launch)."""
    hi = "CURRENT ROW" if include_today else "1 PRECEDING"
    lo = window_days - 1 if include_today else window_days
    vol = vol_col if history_from is None else f"CASE WHEN day_idx >= {int(history_from)} THEN {vol_col} ELSE 0 END"
    con.execute(f"""CREATE OR REPLACE TABLE {dst} AS
        WITH w AS (
          SELECT *, COALESCE(sum({vol}) OVER (PARTITION BY wallet ORDER BY day_idx
                                              RANGE BETWEEN {lo} PRECEDING AND {hi}), 0) v30
          FROM {src})
        SELECT *, CASE WHEN day_idx >= {int(start_day)} THEN {taker_tier_rate_sql('v30')} ELSE 0.0 END rate,
               CASE WHEN day_idx >= {int(start_day)} THEN {taker_tier_rate_sql('v30')} * fee ELSE 0.0 END rebate
        FROM w""")
