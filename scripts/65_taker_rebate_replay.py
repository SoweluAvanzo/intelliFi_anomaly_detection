#!/usr/bin/env python
"""Replay of the platform's taker rebate tiers on the v2 tape (28 May - 31 Aug 2026 of the sample).

From 28 May 2026 the venue returns to each taker a percentage of the taker fees it pays, set by its weighted taker
volume over the previous 30 days (`rebate.TAKER_TIERS`). The payout is not in the exchange logs, so it is replayed from
the published rule on the recorded taker orders and the fees they were charged. Nothing else is assumed.

Stage `extract` (one deduped pass over the taker-order records, block ranges, resumable) writes under --store:
  s9_takerday_fee/  (wallet, day_idx, cls)  taker orders, volume, fees charged, and weighted volume p(1-p)*shares of
                    the orders that paid a fee. `cls` is the category class of `rebate.taker_class_sql`.

Stage `replay` reads the store and writes docs/taker_rebate_replay.json and data/export/taker_rebate_replay/.
It reports the main reading of the rule and three variants (no category multipliers; the 30-day window including the
day itself; tiers starting from zero at launch), so the result can be read as a range.

Memory-safe. Launch inside a scope:
  systemd-run --user --scope -p MemoryMax=7G -p MemorySwapMax=0 \\
      .venv/bin/python scripts/65_taker_rebate_replay.py --memory-limit 3GB --threads 4
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import duckdb                                   # noqa: E402
from intellifi import config as _cfg            # noqa: E402
from intellifi import rebate                    # noqa: E402

TAPE_DIR = _cfg.PARQUET_DIR / "tape_v2"
STORE = "s9_takerday_fee"


def chunk_files() -> list[tuple[int, int, str]]:
    out = []
    for d in sorted(os.listdir(TAPE_DIR)):
        m = re.fullmatch(r"blocks=(\d+)-(\d+)", d)
        p = TAPE_DIR / d / "part.parquet"
        if m and p.exists():
            out.append((int(m.group(1)), int(m.group(2)), p.as_posix()))
    return out


def connect(memory_limit: str, threads: int, work: Path):
    shutil.rmtree(work / "spill", ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(f"PRAGMA memory_limit='{memory_limit}'")
    con.execute(f"SET threads={threads}")
    con.execute("SET preserve_insertion_order=false")
    con.execute(f"SET temp_directory='{(work / 'spill').as_posix()}'")
    con.execute("SET max_temp_directory_size='30GB'")
    return con


def extract(args) -> None:
    store = Path(args.store)
    (store / STORE).mkdir(parents=True, exist_ok=True)
    work = store / "_work_taker"
    con = connect(args.memory_limit, args.threads, work)
    con.execute(f"""CREATE TEMP TABLE tm AS
        SELECT hash(token_id) tok, any_value(feeRate) feeRate, any_value(rho) rho
        FROM read_parquet('{(store / 'token_map.parquet').as_posix()}') GROUP BY 1""")
    chunks = chunk_files()
    b0, b1 = min(c[0] for c in chunks), max(c[1] for c in chunks) + 1
    ranges = list(range(b0, b1, args.step))
    print(f"{len(chunks):,} chunk files; blocks {b0:,}..{b1:,}; {len(ranges)} ranges of {args.step:,}", flush=True)
    t0 = time.time()
    for i, lo in enumerate(ranges):
        hi = min(lo + args.step, b1)
        dest = store / STORE / f"b{lo:09d}.parquet"
        if dest.exists():
            continue
        files = [p for a, b, p in chunks if b >= lo and a < hi]
        if not files:
            continue
        flist = "[" + ",".join(f"'{p}'" for p in files) + "]"
        # same row filter as scripts/62, restricted to taker-order records; dedup on the log key
        con.execute(f"""CREATE OR REPLACE TEMP TABLE f AS
            SELECT CAST(floor(epoch(t.ts_utc) / 86400) AS INTEGER) day_idx, lower(t.maker) wallet, hash(t.token_id) tok,
                   t.price p, t.shares, t.usdc, COALESCE(t.fee_raw, 0) / 1e6 fee
            FROM read_parquet({flist}, union_by_name=true) t
            WHERE t.event='OrderFilled' AND t.exchange IN ('v2_a','v2_b') AND t.is_taker_order
              AND t.block_number >= {lo} AND t.block_number < {hi}
              AND t.price > 0 AND t.price < 1 AND t.shares > 0
            QUALIFY row_number() OVER (PARTITION BY t.tx_hash, t.evt_index) = 1""")
        tmp = dest.with_suffix(".tmp")
        con.execute(f"""COPY (
            SELECT f.wallet, f.day_idx, {rebate.taker_class_sql('m.feeRate', 'm.rho')} cls,
                   count(*) n, sum(f.usdc) usdc, sum(f.fee) fee, count(*) FILTER (WHERE f.fee > 0) n_fee,
                   COALESCE(sum(CASE WHEN f.fee > 0 THEN f.p * (1 - f.p) * f.shares END), 0) wv,
                   sum(f.p * (1 - f.p) * f.shares) wv_all
            FROM f LEFT JOIN tm m ON m.tok = f.tok GROUP BY 1, 2, 3)
            TO '{tmp.as_posix()}' (FORMAT PARQUET, COMPRESSION zstd)""")
        os.replace(tmp, dest)
        n = con.sql("SELECT count(*) FROM f").fetchone()[0]
        el = time.time() - t0
        print(f"  [{i + 1}/{len(ranges)}] blocks {lo:,}: taker orders {int(n):,} ({len(files)} files)  "
              f"elapsed {el / 60:.1f} min  eta {el / (i + 1) * (len(ranges) - i - 1) / 60:.0f} min", flush=True)
    (store / "taker_extract_done.json").write_text(json.dumps(
        {"from_block": b0, "to_block": b1, "step": args.step, "minutes": round((time.time() - t0) / 60, 1)}, indent=1))
    shutil.rmtree(work, ignore_errors=True)


def _mult_sql(weighted: bool) -> str:
    """Weighted volume of a (wallet, day, class) row. With category multipliers the class with no entry in the map
    takes the multiplier implied by its own fee rate (rate / 3%, limited to the range of the published ones)."""
    if not weighted:
        return "wv"
    m = rebate.TAKER_MULT
    return (f"wv * CASE cls WHEN 'sports' THEN {m['sports']} WHEN 'c4' THEN {m['c4']} WHEN 'c5' THEN {m['c5']} "
            f"WHEN 'crypto' THEN {m['crypto']} WHEN 'exempt' THEN 0.0 "
            f"ELSE greatest({m['sports']}, least({m['crypto']}, CASE WHEN wv > 0 THEN fee / wv / 0.03 ELSE 1.0 END)) END")


def replay(args) -> dict:
    store, out_dir = Path(args.store), Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    con = connect(args.memory_limit, args.threads, store / "_work_taker_replay")
    src = (store / STORE / "*.parquet").as_posix()
    S = rebate.TAKER_PROGRAM_START_DAY
    con.execute(f"""CREATE TABLE td AS
        SELECT wallet, day_idx, sum(n) n, sum(usdc) usdc, sum(fee) fee,
               sum({_mult_sql(True)}) wvw, sum(wv) wv1,
               sum(CASE WHEN cls = 'sports' THEN fee ELSE 0 END) fee_sports
        FROM read_parquet('{src}') GROUP BY 1, 2""")
    tot = con.sql("SELECT sum(n), sum(usdc), sum(fee), count(DISTINCT wallet), min(day_idx), max(day_idx), count(*) FROM td").fetchone()
    by_cls = con.sql(f"SELECT cls, sum(n) n, sum(usdc) usdc, sum(fee) fee, sum(wv) wv FROM read_parquet('{src}') GROUP BY 1 ORDER BY fee DESC").df()
    rep = {"rule": {"tiers": [{"floor_weighted_volume": f, "rate": r} for f, r in rebate.TAKER_TIERS],
                    "start_day": S, "start_date": "2026-05-28", "window_days": rebate.TIER_WINDOW_DAYS,
                    "category_multipliers": rebate.TAKER_MULT,
                    "source": "docs.polymarket.com/cn/programs/taker-rebates (old schedule, still shown on 2026-12-14) and "
                              "/programs/fee-and-rebate-changes-november-2026, read through search summaries on 2026-12-14; "
                              "same table in three third-party articles of 22 May, 2 Jun and 17 Nov 2026"},
           "store": {"taker_orders": float(tot[0]), "volume": float(tot[1]), "fees": float(tot[2]), "takers": int(tot[3]),
                     "first_day": int(tot[4]), "last_day": int(tot[5]), "taker_days": int(tot[6]),
                     "by_class": by_cls.to_dict("records")}}
    ref = REPO / "docs" / "asar_rq3.json"
    if ref.exists():
        r = json.loads(ref.read_text())["reconciliation"]
        rep["reconciliation"] = {"taker_orders": [float(tot[0]), float(r["taker_order_records"])],
                                 "volume": [float(tot[1]), float(r["taker_notional_usdc"])],
                                 "fees": [float(tot[2]), float(r["taker_fees_all"])]}
        rep["reconciles"] = bool(abs(tot[0] - r["taker_order_records"]) < 0.5
                                 and abs(tot[1] - r["taker_notional_usdc"]) < 1.0 and abs(tot[2] - r["taker_fees_all"]) < 1.0)
    variants = {"main": dict(vol_col="wvw"),
                "no_category_multipliers": dict(vol_col="wv1"),
                "window_includes_the_day": dict(vol_col="wvw", include_today=True),
                "tiers_start_from_zero_at_launch": dict(vol_col="wvw", history_from=S)}
    rep["variants"] = {}
    for name, kw in variants.items():
        rebate.apply_taker_tiers(con, src="td", dst="tt", **kw)
        a = con.sql(f"""SELECT sum(rebate), sum(CASE WHEN day_idx >= {S} THEN fee END), sum(fee),
                               count(DISTINCT CASE WHEN rebate > 0 THEN wallet END),
                               sum(CASE WHEN day_idx <= 20642 THEN rebate END) FROM tt""").fetchone()
        rep["variants"][name] = {"rebate": float(a[0]), "fees_from_launch": float(a[1]), "fees_whole_sample": float(a[2]),
                                 "pct_of_fees_from_launch": float(100 * a[0] / a[1]),
                                 "pct_of_fees_whole_sample": float(100 * a[0] / a[2]),
                                 "takers_paid": int(a[3]), "rebate_to_2026_07_08": float(a[4])}
        if name == "main":
            con.execute("CREATE TABLE main_t AS SELECT * FROM tt")
    # main reading: who receives it
    con.execute(f"""CREATE TABLE pw AS
        SELECT wallet, sum(usdc) usdc, sum(fee) fee, sum(rebate) rebate, sum(n) n,
               sum(CASE WHEN day_idx >= {S} THEN usdc ELSE 0 END) usdc_p, sum(CASE WHEN day_idx >= {S} THEN fee ELSE 0 END) fee_p,
               max(rate) max_rate, max(v30) max_v30
        FROM main_t GROUP BY 1""")
    rep["by_rate"] = con.sql(f"""SELECT rate, count(DISTINCT wallet) takers, sum(fee) fees, sum(rebate) rebate
        FROM main_t WHERE day_idx >= {S} GROUP BY 1 ORDER BY 1""").df().to_dict("records")
    rep["by_highest_tier_reached"] = con.sql("""SELECT max_rate, count(*) takers, sum(fee) fees, sum(rebate) rebate, sum(usdc) volume
        FROM pw GROUP BY 1 ORDER BY 1""").df().to_dict("records")
    dec = con.sql("""WITH d AS (SELECT *, ntile(10) OVER (ORDER BY usdc) sz FROM pw)
        SELECT sz, count(*) takers, sum(usdc) volume, sum(fee) fees, sum(rebate) rebate,
               100 * sum(fee) / sum(usdc) gross_rate_pct, 100 * (sum(fee) - sum(rebate)) / sum(usdc) net_rate_pct,
               100 * sum(fee_p) / nullif(sum(usdc_p), 0) gross_rate_pct_from_launch,
               100 * (sum(fee_p) - sum(rebate)) / nullif(sum(usdc_p), 0) net_rate_pct_from_launch,
               count(*) FILTER (WHERE rebate > 0) takers_paid
        FROM d GROUP BY 1 ORDER BY 1""").df()
    rep["by_volume_decile"] = dec.to_dict("records")
    c = con.sql("""WITH r AS (SELECT fee, fee - rebate net, rebate, row_number() OVER (ORDER BY fee DESC) rk,
                                    count(*) OVER () n FROM pw WHERE fee > 0)
        SELECT 100 * sum(CASE WHEN rk <= 0.01 * n THEN fee END) / sum(fee), 100 * sum(CASE WHEN rk <= 0.01 * n THEN net END) / sum(net),
               100 * sum(CASE WHEN rk <= 0.01 * n THEN rebate END) / sum(rebate),
               100 * sum(CASE WHEN rk <= 0.10 * n THEN rebate END) / sum(rebate), max(n),
               100 * sum(CASE WHEN rk <= 100 THEN rebate END) / sum(rebate) FROM r""").fetchone()
    rep["concentration"] = {"top1pct_payers_share_of_fees_pct": float(c[0]), "top1pct_payers_share_of_net_fees_pct": float(c[1]),
                            "top1pct_payers_share_of_rebate_pct": float(c[2]), "top10pct_payers_share_of_rebate_pct": float(c[3]),
                            "fee_payers": int(c[4]), "top100_payers_share_of_rebate_pct": float(c[5])}
    # the RQ2 correctors
    corr = _cfg.DATA_DIR / "export" / "rq2_v2_rebates.parquet"
    if corr.exists():
        k = con.sql(f"""WITH k AS (SELECT lower(wallet) wallet FROM '{corr.as_posix()}'),
                             j AS (SELECT k.wallet, COALESCE(p.fee, 0) fee, COALESCE(p.rebate, 0) rebate, COALESCE(p.usdc, 0) usdc,
                                          COALESCE(p.fee_p, 0) fee_p
                                   FROM k LEFT JOIN pw p USING (wallet))
            SELECT count(*), sum(fee), sum(rebate), count(*) FILTER (WHERE rebate > 0), sum(fee_p),
                   median(CASE WHEN fee > 0 THEN rebate / fee END), sum(usdc) FROM j""").fetchone()
        top = con.sql(f"""WITH k AS (SELECT lower(wallet) wallet FROM '{corr.as_posix()}'),
                               j AS (SELECT p.rebate FROM k JOIN pw p USING (wallet) ORDER BY p.rebate DESC LIMIT 100)
            SELECT sum(rebate) FROM j""").fetchone()[0]
        allreb = con.sql("SELECT sum(rebate), sum(fee) FROM pw").fetchone()
        rep["rq2_correctors"] = {"n": int(k[0]), "taker_fees": float(k[1]), "taker_rebate": float(k[2]), "paid": int(k[3]),
                                 "taker_fees_from_launch": float(k[4]), "median_rebate_over_fees": float(k[5]),
                                 "taker_volume": float(k[6]),
                                 "rebate_pct_of_their_fees": float(100 * k[2] / k[1]),
                                 "rebate_pct_of_their_fees_from_launch": float(100 * k[2] / k[4]),
                                 "share_of_all_taker_rebate_pct": float(100 * k[2] / allreb[0]),
                                 "share_of_all_taker_fees_pct": float(100 * k[1] / allreb[1]),
                                 "top100_share_of_their_rebate_pct": float(100 * top / k[2]) if k[2] else None}
        con.execute(f"""COPY (SELECT p.* FROM pw p JOIN (SELECT lower(wallet) wallet FROM '{corr.as_posix()}') k USING (wallet))
                        TO '{(out_dir / 'taker_rebate_correctors.parquet').as_posix()}' (FORMAT PARQUET)""")
    con.execute(f"COPY pw TO '{(out_dir / 'taker_rebate_takers.parquet').as_posix()}' (FORMAT PARQUET, COMPRESSION zstd)")
    dec.to_csv(out_dir / "taker_rebate_by_volume_decile.csv", index=False)
    Path(args.json).write_text(json.dumps(rep, indent=1))
    shutil.rmtree(store / "_work_taker_replay", ignore_errors=True)
    return rep


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=["extract", "replay", "all"], default="all")
    ap.add_argument("--store", default=str(_cfg.PARQUET_DIR / "asar"))
    ap.add_argument("--out", default=str(_cfg.DATA_DIR / "export" / "taker_rebate_replay"))
    ap.add_argument("--json", default=str(REPO / "docs" / "taker_rebate_replay.json"))
    ap.add_argument("--memory-limit", default="3GB")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--step", type=int, default=100_000, help="blocks per dedup range")
    args = ap.parse_args()
    if args.stage in ("extract", "all"):
        extract(args)
    if args.stage in ("replay", "all"):
        rep = replay(args)
        m = rep["variants"]["main"]
        print(f"taker rebate, main reading: ${m['rebate']:,.0f} = {m['pct_of_fees_from_launch']:.2f}% of fees from launch, "
              f"{m['pct_of_fees_whole_sample']:.2f}% of all fees; takers paid {m['takers_paid']:,}; reconciles {rep.get('reconciles')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
