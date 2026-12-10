#!/usr/bin/env python
"""What the fee takes from corrective trades in negRisk families (v2 tape), and what exempting them would cost.

Thin orchestrator over `intellifi.correction.corrective_trade_fees`: builds the canonical taker-trade table of
`scripts/47`, runs the episode pass with volume, fee and profit attached to every trade, reconciles the counts
and sums with data/export/rq2_v2_{wallets,events}.parquet, and writes docs/corrective_trade_fees.json.

The platform totals used to scale the result (taker fees charged and the rebate pool) are read from
docs/asar_rq3.json (`scripts/59`) unless given on the command line.

Memory-safe. Launch inside a scope (about 10 minutes):
  systemd-run --user --scope -p MemoryMax=9G -p MemorySwapMax=0 \\
      .venv/bin/python scripts/63_corrective_trade_fees.py
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import duckdb                                   # noqa: E402
from intellifi import config as _cfg            # noqa: E402
from intellifi import correction                # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fills", default=str(_cfg.PARQUET_DIR / "negrisk_v2" / "fills.parquet"))
    ap.add_argument("--ref-prefix", default=str(_cfg.DATA_DIR / "export" / "rq2_v2"),
                    help="prefix of the scripts/47 outputs to reconcile against; empty to skip")
    ap.add_argument("--json", default=str(REPO / "docs" / "corrective_trade_fees.json"))
    ap.add_argument("--totals", default=str(REPO / "docs" / "asar_rq3.json"),
                    help="JSON with pools.actual_taker_fees and pools.rebate_pool_actual_fees_x_rho")
    ap.add_argument("--replay", default=str(REPO / "docs" / "rebate_tier_replay.json"),
                    help="scripts/62 output; its whole-sample pool (fees charged x dated rebate shares, market by "
                         "market) is used as the rebate pool when the file exists")
    ap.add_argument("--platform-fees", type=float, default=None, help="taker fees charged on the platform, USDC")
    ap.add_argument("--rebate-pool", type=float, default=None, help="maker rebate pool of the sample, USDC")
    ap.add_argument("--memory-limit", default="4GB")
    ap.add_argument("--threads", type=int, default=4)
    args = ap.parse_args()

    plat, pool = args.platform_fees, args.rebate_pool
    if pool is None and args.replay and Path(args.replay).exists():
        pool = json.loads(Path(args.replay).read_text())["totals_whole_sample_truncated_history"]["pool"]
    if plat is None or pool is None:
        pools = json.loads(Path(args.totals).read_text())["pools"]
        plat = pools["actual_taker_fees"] if plat is None else plat
        pool = pools["rebate_pool_actual_fees_x_rho"] if pool is None else pool

    work = _cfg.DATA_DIR / "_corrective_fees_tmp"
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
        res = correction.corrective_trade_fees(con, plat, pool, ref_prefix=args.ref_prefix or None)
        con.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if "reconciliation" in res:
        print("\nreconciliation with the scripts/47 outputs (this run, reference):")
        for k, v in res["reconciliation"].items():
            print(f"  {k:24s} {v['this_run']:>20,.4f} {v['reference']:>20,.4f}")
        print("RECONCILES" if res["reconciles"] else "DOES NOT RECONCILE")
    a = res["all_negrisk_taker_trades"]
    print(f"\nall taker trades in these families: {a['n']:,}; volume ${a['usdc']/1e6:,.1f}M; "
          f"fees ${a['fee']/1e6:,.2f}M; profit before fees ${a['pnl']/1e6:,.2f}M")
    print(f"{'corrective trade defined as':52s} {'trades':>10s} {'volume $M':>10s} {'fees $M':>8s} "
          f"{'profit before fees $M':>22s} {'fee %':>6s} {'edge %':>7s} {'% platform fees':>16s} {'% of pool':>10s}")
    for r in res["rules"].values():
        print(f"{r['label']:52s} {r['n']:>10,} {r['usdc']/1e6:>10,.1f} {r['fee']/1e6:>8,.3f} "
              f"{r['pnl_before_fees']/1e6:>22,.3f} {r['fee_pct_of_volume']:>6.2f} {r['edge_pct_of_volume']:>7.2f} "
              f"{r['pct_of_platform_fees']:>16.2f} {r['pct_of_rebate_pool']:>10.2f}")
    x = res["anti_corrective"]
    print(f"trades that widen the gap: {x['n']:,}; volume ${x['usdc']/1e6:,.1f}M; fees ${x['fee']/1e6:,.3f}M; "
          f"profit before fees ${x['pnl']/1e6:,.3f}M")
    Path(args.json).write_text(json.dumps(res, indent=1))
    print("wrote", args.json, f"({time.time() - t0:.0f}s)")
    return 0 if res["reconciles"] is not False else 1


if __name__ == "__main__":
    raise SystemExit(main())
