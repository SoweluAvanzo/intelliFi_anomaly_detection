#!/usr/bin/env python
"""ASAR counterfactual-rebate study, step 1: one deduped pass over the v2 tape -> additive stores.

Loading every tape file into pandas is fatal at ~47 GB, and the tape has row conventions that are easy
to misread. This pass is memory-safe and keeps enough information to evaluate the rule both when every
row is read as a maker fill and under the tape's
verified conventions (see `tape_v2.py` and `scripts/28_v2_platform.py`):

  * a row is either a maker-order fill (`is_taker_order = FALSE`: `maker` = liquidity provider,
    `taker` = aggressor wallet) or a taker-order record (`is_taker_order = TRUE`: `maker` = the
    AGGRESSOR wallet, `taker` = the exchange contract, the fee lives here);
  * `side` is the side of the order's OWNER (the `maker` field), on that row's own token;
  * chunks overlap, so `(tx_hash, evt_index)` is deduplicated inside each block range (duplicates
    never straddle a block, so range-partitioned dedup is exact);
  * outcomes come from the on-chain registry (`ctf_v2_conditions`: token0/token1 +
    `winning_outcome_index`), which covers negRisk and every outcome label.

Stores written under --out (one parquet per block range, re-aggregated by step 2):
  s1_wallet/     (wallet, is_tk)             fill counts, volume, scored volume, owner-win volume,
                                             price-implied owner-win volume, owner PnL, fee equivalent
  s2_walletday/  (wallet, is_tk, day_idx)       the same core sums per UTC day (exit detection, persistence)
  s3_tokhour/    (token hash, hour)          last price in the hour (hourly move for the attack model)
  s4_totals/     small QA / pool totals      record type, label class, scored, self-trade, month
  s5_pricebkt/   (is_tk, implied-prob bin)   maker-row volume and realised counterparty wins by price

Memory-safe. Launch inside a scope:
  systemd-run --user --scope -p MemoryMax=7G -p MemorySwapMax=0 \\
      .venv/bin/python scripts/58_asar_extract.py --memory-limit 3GB --threads 4
Resumable: a block range whose five outputs exist is skipped.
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
from intellifi.rebate import _FEERATE, _RHO     # noqa: E402

TAPE_DIR = _cfg.PARQUET_DIR / "tape_v2"
REG = _cfg.PARQUET_DIR / "ctf_v2_conditions.parquet"
CLOB = _cfg.PARQUET_DIR / "clob_markets" / "tokens.parquet"
STORES = ("s1_wallet", "s2_walletday", "s3_tokhour", "s4_totals", "s5_pricebkt")

# order-owner quantities on a row (owner = `maker` field; `side` is the owner's side)
OWN_WIN = "(CASE WHEN side='BUY' THEN won ELSE 1-won END)"                # NULL when unresolved
OWN_Q = "(CASE WHEN side='BUY' THEN price ELSE 1-price END)"              # price-implied owner win prob
OWN_PNL = "(CASE WHEN side='BUY' THEN (won-price)*shares ELSE (price-won)*shares END)"
OK = "(price>0 AND price<1 AND shares>0 AND usdc>0)"


def chunk_files() -> list[tuple[int, int, str]]:
    out = []
    for d in sorted(os.listdir(TAPE_DIR)):
        m = re.fullmatch(r"blocks=(\d+)-(\d+)", d)
        p = TAPE_DIR / d / "part.parquet"
        if m and p.exists():
            out.append((int(m.group(1)), int(m.group(2)), p.as_posix()))
    return out


def build_token_map(con, path: Path) -> None:
    """token_id -> won (1/0/NULL), category feeRate & rho, clob outcome-label class."""
    if path.exists():
        return
    con.execute(f"""CREATE OR REPLACE TEMP TABLE regtok AS
        SELECT token0 AS token_id, lower(condition_id) cid,
               CASE WHEN winning_outcome_index IS NULL THEN NULL
                    WHEN winning_outcome_index = 0 THEN 1 ELSE 0 END AS won
        FROM read_parquet('{REG.as_posix()}') WHERE token0 IS NOT NULL
        UNION ALL
        SELECT token1, lower(condition_id),
               CASE WHEN winning_outcome_index IS NULL THEN NULL
                    WHEN winning_outcome_index = 1 THEN 1 ELSE 0 END
        FROM read_parquet('{REG.as_posix()}') WHERE token1 IS NOT NULL""")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE condfee AS
        SELECT lower(condition_id) cid, any_value({_FEERATE}) feeRate, any_value({_RHO}) rho
        FROM read_parquet('{CLOB.as_posix()}') WHERE condition_id IS NOT NULL GROUP BY 1""")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE lab AS
        SELECT token_id, CASE WHEN lower(trim(any_value(outcome))) IN ('yes','no') THEN 'yesno' ELSE 'other' END lab
        FROM read_parquet('{CLOB.as_posix()}') WHERE token_id IS NOT NULL AND token_id<>'' GROUP BY 1""")
    tmp = path.with_suffix(".tmp")
    con.execute(f"""COPY (
        SELECT r.token_id, any_value(r.won) won, any_value(f.feeRate) feeRate, any_value(f.rho) rho,
               COALESCE(any_value(l.lab), 'none') lab
        FROM regtok r LEFT JOIN condfee f USING (cid) LEFT JOIN lab l ON l.token_id = r.token_id
        GROUP BY r.token_id) TO '{tmp.as_posix()}' (FORMAT PARQUET, COMPRESSION zstd)""")
    os.replace(tmp, path)
    for t in ("regtok", "condfee", "lab"):
        con.execute(f"DROP TABLE {t}")


def copy_out(con, sql: str, dest: Path) -> None:
    tmp = dest.with_suffix(".tmp")
    con.execute(f"COPY ({sql}) TO '{tmp.as_posix()}' (FORMAT PARQUET, COMPRESSION zstd)")
    os.replace(tmp, dest)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(_cfg.PARQUET_DIR / "asar"))
    ap.add_argument("--memory-limit", default="3GB")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--step", type=int, default=100_000, help="blocks per dedup range")
    ap.add_argument("--from-block", type=int, default=None)
    ap.add_argument("--to-block", type=int, default=None, help="exclusive")
    args = ap.parse_args()

    out = Path(args.out)
    for s in STORES:
        (out / s).mkdir(parents=True, exist_ok=True)
    work = out / "_work"
    shutil.rmtree(work / "spill", ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)

    con = duckdb.connect()
    con.execute(f"PRAGMA memory_limit='{args.memory_limit}'")
    con.execute(f"SET threads={args.threads}")
    con.execute("SET preserve_insertion_order=false")
    con.execute(f"SET temp_directory='{(work / 'spill').as_posix()}'")
    con.execute("SET max_temp_directory_size='30GB'")

    build_token_map(con, out / "token_map.parquet")
    con.execute(f"CREATE TEMP TABLE tm AS SELECT * FROM read_parquet('{(out / 'token_map.parquet').as_posix()}')")
    n_tm = con.sql("SELECT count(*), count(won), count(feeRate) FROM tm").fetchone()
    print(f"token map: {n_tm[0]:,} tokens, {n_tm[1]:,} resolved, {n_tm[2]:,} with a fee category", flush=True)

    chunks = chunk_files()
    b0 = min(c[0] for c in chunks) if args.from_block is None else args.from_block
    b1 = max(c[1] for c in chunks) + 1 if args.to_block is None else args.to_block
    ranges = list(range(b0, b1, args.step))
    print(f"{len(chunks):,} chunk files; blocks {b0:,}..{b1:,}; {len(ranges)} ranges of {args.step:,}", flush=True)

    t0 = time.time()
    tot_raw = tot_dedup = 0
    for i, lo in enumerate(ranges):
        hi = min(lo + args.step, b1)
        tag = f"b{lo:09d}"
        dests = {s: out / s / f"{tag}.parquet" for s in STORES}
        if all(p.exists() for p in dests.values()):
            continue
        files = [p for a, b, p in chunks if b >= lo and a < hi]
        if not files:
            continue
        flist = "[" + ",".join(f"'{p}'" for p in files) + "]"
        src = (f"read_parquet({flist}, union_by_name=true) t WHERE t.event='OrderFilled' "
               f"AND t.exchange IN ('v2_a','v2_b') AND t.block_number >= {lo} AND t.block_number < {hi}")
        n_raw = con.sql(f"SELECT count(*) FROM {src}").fetchone()[0]
        con.execute(f"""CREATE OR REPLACE TEMP TABLE d AS
            SELECT t.block_number, t.evt_index, epoch(t.ts_utc) AS ep, t.maker, t.taker, t.side, t.token_id,
                   t.usdc, t.shares, t.price, t.is_taker_order AS is_tk, t.fee_raw
            FROM {src}
            QUALIFY row_number() OVER (PARTITION BY t.tx_hash, t.evt_index) = 1""")
        con.execute(f"""CREATE OR REPLACE TEMP TABLE e AS
            SELECT d.*, m.won, m.feeRate, m.rho, COALESCE(m.lab, 'unmapped') lab,
                   (m.token_id IS NOT NULL) in_reg, {OK} ok
            FROM d LEFT JOIN tm m ON m.token_id = d.token_id""")
        con.execute("DROP TABLE d")
        n_dedup = con.sql("SELECT count(*) FROM e").fetchone()[0]

        copy_out(con, f"""
            SELECT maker AS wallet, is_tk,
                   count(*) n, sum(usdc) usdc, sum(shares) shares,
                   count(won) n_scored,
                   sum(CASE WHEN won IS NOT NULL THEN usdc END) scored_usdc,
                   sum(usdc * {OWN_WIN}) own_win_usdc,
                   sum(CASE WHEN won IS NOT NULL THEN usdc * {OWN_Q} END) exp_own_usdc,
                   sum({OWN_PNL}) own_pnl,
                   sum(feeRate * price * (1-price) * shares) fee_equiv,
                   sum(rho * feeRate * price * (1-price) * shares) rebate_model,
                   sum(CASE WHEN feeRate IS NULL THEN price * (1-price) * shares END) pq_unmapped,
                   sum(fee_raw) / 1e6 fee_paid
            FROM e WHERE ok AND maker <> taker GROUP BY 1, 2""", dests["s1_wallet"])
        copy_out(con, f"""
            SELECT maker AS wallet, is_tk, CAST(floor(ep / 86400) AS INTEGER) AS day_idx,
                   sum(usdc) usdc,
                   sum(CASE WHEN won IS NOT NULL THEN usdc END) scored_usdc,
                   sum(usdc * {OWN_WIN}) own_win_usdc,
                   sum(CASE WHEN won IS NOT NULL THEN usdc * {OWN_Q} END) exp_own_usdc,
                   sum({OWN_PNL}) own_pnl
            FROM e WHERE ok AND maker <> taker GROUP BY 1, 2, 3""", dests["s2_walletday"])
        copy_out(con, """
            SELECT hash(token_id) tok, CAST(floor(ep / 3600) AS INTEGER) AS hr,
                   arg_max(price, block_number * 1000000 + evt_index) last_price,
                   max(block_number * 1000000 + evt_index) k,
                   sum(CASE WHEN is_tk THEN usdc END) tk_usdc, count(*) n
            FROM e WHERE ok GROUP BY 1, 2""", dests["s3_tokhour"])
        copy_out(con, f"""
            SELECT is_tk, ok, (maker = taker) self_row, lab, in_reg, (won IS NOT NULL) scored, side,
                   CAST(floor(ep / 86400 / 30.4375) AS INTEGER) AS m30,
                   min(ep) ep_min, max(ep) ep_max,
                   count(*) n, sum(usdc) usdc, sum(fee_raw) / 1e6 fee,
                   sum({OWN_PNL}) own_pnl, sum(feeRate * price * (1-price) * shares) fee_equiv,
                   sum(price * (1-price) * shares) pq, {n_raw} AS raw_rows_in_range, {n_dedup} AS dedup_rows_in_range
            FROM e GROUP BY ALL""", dests["s4_totals"])
        # maker rows by the COUNTERPARTY's price-implied win probability (1 - owner's), 20 bins
        copy_out(con, f"""
            SELECT is_tk, LEAST(CAST(floor((1 - {OWN_Q}) * 20) AS INTEGER), 19) qbin,
                   COALESCE(feeRate, -1) feeRate,
                   count(*) n, sum(usdc) usdc,
                   sum(usdc * (1 - {OWN_Q})) exp_cp_usdc,
                   sum(usdc * (1 - {OWN_WIN})) cp_win_usdc,
                   sum(-{OWN_PNL}) cp_pnl,
                   sum(price * (1-price) * shares) pq
            FROM e WHERE ok AND maker <> taker AND won IS NOT NULL GROUP BY ALL""", dests["s5_pricebkt"])
        con.execute("DROP TABLE e")
        tot_raw += n_raw
        tot_dedup += n_dedup
        el = time.time() - t0
        done = i + 1
        print(f"  [{done}/{len(ranges)}] blocks {lo:,}: raw {n_raw:,} -> dedup {n_dedup:,} "
              f"({len(files)} files)  elapsed {el/60:.1f} min  eta {el/done*(len(ranges)-done)/60:.0f} min",
              flush=True)

    (out / "extract_done.json").write_text(json.dumps(
        {"from_block": b0, "to_block": b1, "step": args.step, "ranges": len(ranges),
         "raw_rows_this_run": tot_raw, "dedup_rows_this_run": tot_dedup,
         "minutes": round((time.time() - t0) / 60, 1)}, indent=1))
    shutil.rmtree(work / "spill", ignore_errors=True)
    print("extract done", flush=True)
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
