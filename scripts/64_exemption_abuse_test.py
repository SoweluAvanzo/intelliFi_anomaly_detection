#!/usr/bin/env python
"""Can the fee exemption for corrective trades be claimed by opening a price gap on purpose? (v2 tape)

Thin orchestrator over `intellifi.exemption.abuse_test`. Builds the canonical taker-trade table of `scripts/47`,
repeats the episode pass of `scripts/63` keeping the state of every trade, checks that it reproduces the counts
and sums of docs/corrective_trade_fees.json, recomputes the price sums and the episode flags of a sample of
families by a second method, and writes docs/exemption_abuse_test.json.

Memory-safe. Launch inside a scope (about 20 minutes):
  systemd-run --user --scope -p MemoryMax=12G -p MemorySwapMax=0 \\
      .venv/bin/python scripts/64_exemption_abuse_test.py
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import duckdb                                   # noqa: E402
from intellifi import config as _cfg            # noqa: E402
from intellifi import correction, exemption     # noqa: E402


def verify(arr: dict, n_random: int, seed: int, rnd: bool, max_cells: float = 4e7) -> dict:
    """Check the pass on a sample of families: recompute the price sums by forward-filling a table, and
    re-derive the episode flags from the definition, once from the pass's own sums and once from the
    recomputed ones. Without rounding, the last comparison can differ in families where a gap sits exactly on
    a threshold, because the two methods add the prices in a different order; those families are counted."""
    fid, tid, ncand = arr["fid"], arr["tid"], arr["ncand"]
    fams, counts = np.unique(fid, return_counts=True)
    cells = counts * np.array([ncand[int(f)] for f in fams])
    eligible = np.array([ncand[int(f)] >= correction.MIN_CAND for f in fams]) & (cells <= max_cells)
    rng = np.random.default_rng(seed)
    pick = set(rng.choice(fams[eligible], size=min(n_random, int(eligible.sum())), replace=False).tolist())
    pick |= set(fams[eligible][np.argsort(counts[eligible])[::-1][:5]].tolist())      # and the five largest
    pick = sorted(pick)
    idx, sb, sa = exemption.recompute_sums(fid, tid, arr["ts"], arr["price"], ncand, pick)
    Sb, Sa, op, ex = arr["Sb"][idx], arr["Sa"][idx], arr["opener"][idx], arr["exempt"][idx]
    nan_ok = bool(np.array_equal(np.isnan(sb), np.isnan(Sb)) and np.array_equal(np.isnan(sa), np.isnan(Sa)))
    d_b = np.abs(sb - Sb); d_a = np.abs(sa - Sa)
    max_diff = float(max(np.nanmax(d_b) if np.isfinite(d_b).any() else 0.0,
                         np.nanmax(d_a) if np.isfinite(d_a).any() else 0.0))
    with np.errstate(invalid="ignore"):
        ga, gb = np.abs(sa - 1), np.abs(sb - 1)
        tie = ((np.abs(ga - correction.HIGH) < 1e-9) | (np.abs(ga - correction.LOW) < 1e-9)
               | (np.abs(ga - gb) < 1e-9))
    cut = np.flatnonzero(np.diff(fid[idx])) + 1
    own = [0, 0]; other = [0, 0]; other_clean = [0, 0]; fam_tie = 0; trades_clean = 0
    for lo, hi in zip(np.r_[0, cut], np.r_[cut, len(idx)]):
        o1, e1 = exemption.recompute_flags(Sb[lo:hi], Sa[lo:hi], rnd=rnd)       # from the pass's own sums
        o2, e2 = exemption.recompute_flags(sb[lo:hi], sa[lo:hi], rnd=rnd)       # from the recomputed sums
        own[0] += int((o1 != op[lo:hi]).sum()); own[1] += int((e1 != ex[lo:hi]).sum())
        d = int((o2 != op[lo:hi]).sum()), int((e2 != ex[lo:hi]).sum())
        other[0] += d[0]; other[1] += d[1]
        if tie[lo:hi].any():
            fam_tie += 1
        else:
            other_clean[0] += d[0]; other_clean[1] += d[1]; trades_clean += hi - lo
    agrees = nan_ok and max_diff < 1e-9 and own == [0, 0] and other_clean == [0, 0] and (other == [0, 0] or not rnd)
    return {"families": len(pick), "trades": int(len(idx)), "exempt_trades_in_sample": int(ex.sum()),
            "openings_in_sample": int(op.sum()),
            "sums_defined_on_the_same_trades": nan_ok, "largest_difference_in_a_sum": max_diff,
            "flags_from_the_definition_on_the_pass_sums_that_differ": {"opening": own[0], "exempt": own[1]},
            "flags_from_the_recomputed_sums_that_differ": {"opening": other[0], "exempt": other[1]},
            "same_in_families_without_a_gap_on_a_threshold": {"opening": other_clean[0], "exempt": other_clean[1],
                                                              "trades_compared": int(trades_clean)},
            "families_with_a_gap_exactly_on_a_threshold": fam_tie,
            "trades_with_a_gap_exactly_on_a_threshold": int(np.nansum(tie)),
            "agrees": bool(agrees)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fills", default=str(_cfg.PARQUET_DIR / "negrisk_v2" / "fills.parquet"))
    ap.add_argument("--ref", default=str(REPO / "docs" / "corrective_trade_fees.json"),
                    help="scripts/63 output to reconcile against; empty to skip")
    ap.add_argument("--json", default=str(REPO / "docs" / "exemption_abuse_test.json"))
    ap.add_argument("--platform-fees", type=float, default=None,
                    help="taker fees charged on the platform, USDC; default: the value recorded in --ref")
    ap.add_argument("--alpha", type=float, default=exemption.ALPHA)
    ap.add_argument("--verify-families", type=int, default=500)
    ap.add_argument("--seed", type=int, default=20261213)
    ap.add_argument("--memory-limit", default="4GB")
    ap.add_argument("--threads", type=int, default=4)
    args = ap.parse_args()

    ref = json.loads(Path(args.ref).read_text()) if args.ref and Path(args.ref).exists() else None
    plat = args.platform_fees if args.platform_fees is not None else (ref or {}).get("inputs", {}).get("platform_fees")
    if plat is None:
        raise SystemExit("platform fees unknown: pass --platform-fees or a --ref that records them")

    work = _cfg.DATA_DIR / "_exemption_abuse_tmp"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    t0 = time.time()
    try:
        con = duckdb.connect((work / "w.db").as_posix())
        con.execute(f"PRAGMA memory_limit='{args.memory_limit}'")
        con.execute(f"SET threads={args.threads}")
        con.execute("SET preserve_insertion_order=false")
        con.execute(f"SET temp_directory='{(work / 'spill').as_posix()}'")
        con.execute("SET max_temp_directory_size='60GB'")
        n = correction.build_canonical(con, args.fills)
        print(f"canonical taker trades: {n:,}  ({time.time() - t0:.0f}s)", flush=True)
        dup = con.execute("SELECT count(*) - count(DISTINCT (block_number, evt_index)) FROM C").fetchone()[0]
        con.execute("SET memory_limit='2GB'")
        res = exemption.abuse_test(con, plat, ref=ref, alpha=args.alpha, return_arrays=True)
        print(f"reference pass done  ({time.time() - t0:.0f}s)", flush=True)
        arr = res.pop("_arrays")
        res["duplicate_log_positions_in_the_trade_table"] = int(dup)
        res["independent_recomputation"] = verify(arr, args.verify_families, args.seed, rnd=False)
        del arr
        # the same test with gaps rounded to 1e-9, so that no result rests on how a tie at a threshold falls
        rr = exemption.abuse_test(con, plat, ref=None, alpha=args.alpha, return_arrays=True, round_gaps=True)
        print(f"tie-robust pass done  ({time.time() - t0:.0f}s)", flush=True)
        arr = rr.pop("_arrays")
        rr["independent_recomputation"] = verify(arr, args.verify_families, args.seed, rnd=True)
        del arr
        res["with_gaps_rounded_to_1e-9"] = rr
        con.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if "reconciliation" in res:
        print("\nreconciliation with scripts/63 (this run, reference):")
        for k, v in res["reconciliation"].items():
            print(f"  {k:26s} {v['this_run']:>20,.4f} {v['reference']:>20,.4f}")
    print("internal consistency:", res["internal_consistency"])
    print("RECONCILES" if res["reconciles"] else "DOES NOT RECONCILE")
    v = res["independent_recomputation"]
    print(f"second method on {v['families']:,} families, {v['trades']:,} trades: "
          f"{'AGREES' if v['agrees'] else 'DISAGREES'} {v}")

    o, lev = res["openings"], res["leverage"]
    print(f"\nepisodes opened: {o['n']:,} ({o['closed']:,} closed); capital at risk plus fee of the opening trade: "
          f"median ${o['capital_at_risk_plus_fee_usd']['p50']:.2f}, p90 ${o['capital_at_risk_plus_fee_usd']['p90']:.2f}; "
          f"below $1: {o['below_1_usd_pct']:.1f}%, below $5: {o['below_5_usd_pct']:.1f}%")
    print(f"fees waived ${lev['fees_waived_total']:,.0f}; by cost of the opening trade:")
    for k, b in lev["by_cost_of_the_opening_trade"].items():
        print(f"  {k:18s} episodes {b['episodes']:>8,}  opening cost ${b['opening_cost']:>12,.0f}  "
              f"fees waived ${b['fees_waived']:>10,.0f} ({b['fees_waived_pct_of_total']:.1f}%)")
    for k, j in res["single_trade_gap_moves"].items():
        s = j["at_risk_below_5_usd"]
        print(f"{k}: {j['n']:,} trades, {j['below_5_usd_pct']:.1f}% with under $5 at risk "
              f"({s['per_day']:,.0f} a day, {s['families']:,} families holding "
              f"{s['family_fees_in_families_with_1_or_more_pct']:.1f}% of family fees)")
    print("\nfees of non-exempt trades above a given fee (all family trades):")
    for k, e in res["exposure"]["not_exempt_all_family_trades"].items():
        print(f"  {k:22s} trades {e['trades']:>10,}  fees ${e['fees']:>12,.0f}  {e['pct_of_platform_fees']:.2f}% of platform fees")
    print("\nguards (fees waived, % of plain exemption, share to correctors, % of correctors' waiver kept):")
    for k, g in res["guards"].items():
        print(f"  {k:42s} ${g['fees_waived']:>10,.0f} {g['pct_of_plain_exemption']:>6.1f}% "
              f"{g['share_to_correctors_pct']:>6.1f}% {g['pct_of_correctors_waiver_kept']:>6.1f}%")
    for name in ("A", "B"):
        b = res["budget_variants"][name]
        print(f"budget variant {name}: waives ${b['fees_waived']:,.0f} ({b['pct_of_plain_exemption']:.1f}% of plain), "
              f"{b['share_to_correctors_pct']:.1f}% to correctors; ceiling {b['most_it_can_ever_waive_pct_of_platform_fees']:.2f}% "
              f"of platform fees; within budget in every family: {b['never_exceeds_budget_in_any_family']}")
    rr = res["with_gaps_rounded_to_1e-9"]
    v2 = rr["independent_recomputation"]
    print(f"\ntie-robust run: internal consistency {all(rr['internal_consistency'].values())}; second method "
          f"{'AGREES' if v2['agrees'] else 'DISAGREES'} {v2}")
    print(f"{'':44s} {'reference':>14s} {'tie-robust':>14s}")
    for label, get in (("episodes opened", lambda r: r["openings"]["n"]),
                       ("exempt trades", lambda r: r["totals"]["exempt_trades"]),
                       ("fees waived, plain exemption", lambda r: r["totals"]["exempt_fees"]),
                       ("openings below $5 at risk, %", lambda r: r["openings"]["below_5_usd_pct"]),
                       ("fees waived, budget variant A", lambda r: r["budget_variants"]["A"]["fees_waived"]),
                       ("fees waived, budget variant B", lambda r: r["budget_variants"]["B"]["fees_waived"])):
        print(f"  {label:42s} {get(res):>14,.2f} {get(rr):>14,.2f}")
    Path(args.json).write_text(json.dumps(res, indent=1))
    print("wrote", args.json, f"({time.time() - t0:.0f}s)")
    good = res["reconciles"] and v["agrees"] and dup == 0 and all(rr["internal_consistency"].values()) and v2["agrees"]
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(main())
