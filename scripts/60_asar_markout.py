#!/usr/bin/env python
"""ASAR repaired score, step 1: per-maker adverse-selection measures on the full v2 tape.

`scripts/59` shows that CPWinRate follows the price level of a maker's fills. This pass
builds the price-neutral replacements so they can be compared for stability:

  * resolution-based, price removed: for each maker fill, counterparty win minus the probability the
    price implied (`ex_usdc`), and the same surprise divided by its standard deviation
    sqrt(q(1-q)) so every price level carries the same noise (`z_usdc`);
  * short-horizon markout, exactly as `scripts/40_maker_markout.py` defines it: forward price = the
    first per-second taker VWAP of the same token in [t+D, t+D+max(2D,900)], markout per share =
    p_fwd - p_fill for a maker BUY, p_fill - p_fwd for a maker SELL (negative = picked off).

Unlike scripts/40 (token-bucketed, whole-tape aggregates) this pass is block-range partitioned with
a forward margin, so it reads the tape once and keeps partials that allow split-sample tests.

Stores under --out (select with --stores):
  s6_makerday/  (wallet, day_idx)  fills, volume, modeled fee and rebate, resolution-based sums,
                                   and per horizon: matched fills, shares, volume, modeled fee, dollar
                                   markout, and for each clip c (cents) the per-share move clipped at
                                   +/- c summed with share weights (dolw<c>) and with fee weights
                                   (fdolw<c>; a fill then counts in the score only as much as it paid)
  s6_totals/    (horizon)          maker fills, coverage, share and dollar sums, margin check;
                                   reconciles against docs/maker_markout.json
  s7_makerbin/  (wallet, day parity, half, price bin, fee class)
                                   the ADVERSE move (= -markout, positive = against the maker) summed
                                   raw and clipped, with share and fee weights. Clipping a skewed move
                                   biases it by price level (at favourite prices adverse moves are
                                   frequent and small, favourable ones rare and large), so the clipped
                                   score has to be compared with the platform average for the same
                                   price bin; this store carries the bin. Two forward prices:
                                     _60  first taker trade >= 60 s later (the scripts/40 definition);
                                     _w   volume-weighted taker price over the five whole minutes that
                                          start one to two minutes after the fill, with the fill's
                                          weight capped by the volume that traded in that window
                                          (cover = min(1, window shares / fill shares)). One small
                                          later print cannot set this price for a large fill, which is
                                          what a deployable rule needs.

Reconciliation with the committed whole-tape markout (docs/maker_markout.json). `scripts/40` applies no
exchange filter, and the tape folder still holds about one million maker fills emitted by other
contracts (mostly 0xe3333700...), which the two-exchange tape definition excludes. `--all-emitters`
reproduces the scripts/40 universe and writes totals only (s6_totals_all/), so the range-partitioned
method can be checked against the committed figures to the last fill.

Memory-safe. Launch inside a scope:
  systemd-run --user --scope -p MemoryMax=7G -p MemorySwapMax=0 \\
      .venv/bin/python scripts/60_asar_markout.py --memory-limit 3GB --threads 4
Resumable: a block range whose selected outputs exist is skipped.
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

TAPE_DIR = _cfg.PARQUET_DIR / "tape_v2"
HORIZONS = (60, 300, 3600)                      # s6
S7_HORIZONS = (60,)                             # s7 first-trade horizons; the window variant is always added
WIN_MINUTES = (2, 3, 4, 5, 6)                   # forward window: whole minutes m0+2 .. m0+6 after the fill's minute m0
WIN_NEED_S = 60 * (max(WIN_MINUTES) + 1)
STORE_DIRS = {"s6": ("s6_makerday", "s6_totals"), "s7": ("s7_makerbin",), "t": ("s6_totals_all",)}

# maker-row quantities (owner = `maker`; `side` is the owner's side on the row's own token)
OWN_WIN = "(CASE WHEN side='BUY' THEN won ELSE 1-won END)"
OWN_Q = "(CASE WHEN side='BUY' THEN p ELSE 1-p END)"
OWN_PNL = "(CASE WHEN side='BUY' THEN (won-p)*shares ELSE (p-won)*shares END)"
# counterparty's price-implied win probability, 24 bins (5-cent bins, finer at both ends)
CP_Q = "(CASE WHEN f.side='BUY' THEN 1-f.p ELSE f.p END)"
PBIN = (f"(CASE WHEN {CP_Q} < 0.01 THEN 0 WHEN {CP_Q} < 0.02 THEN 1 WHEN {CP_Q} < 0.05 THEN 2 "
        f"WHEN {CP_Q} >= 0.99 THEN 23 WHEN {CP_Q} >= 0.98 THEN 22 WHEN {CP_Q} >= 0.95 THEN 21 "
        f"ELSE 2 + CAST(floor({CP_Q} * 20) AS INTEGER) END)")


def chunk_files() -> list[tuple[int, int, str]]:
    out = []
    for d in sorted(os.listdir(TAPE_DIR)):
        m = re.fullmatch(r"blocks=(\d+)-(\d+)", d)
        p = TAPE_DIR / d / "part.parquet"
        if m and p.exists():
            out.append((int(m.group(1)), int(m.group(2)), p.as_posix()))
    return out


def copy_out(con, sql: str, dest: Path) -> None:
    tmp = dest.with_suffix(".tmp")
    con.execute(f"COPY ({sql}) TO '{tmp.as_posix()}' (FORMAT PARQUET, COMPRESSION zstd)")
    os.replace(tmp, dest)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(_cfg.PARQUET_DIR / "asar"))
    ap.add_argument("--stores", default="s6,s7", help="comma list of s6, s7")
    ap.add_argument("--all-emitters", action="store_true",
                    help="no exchange filter (the scripts/40 universe); writes totals only, to s6_totals_all/")
    ap.add_argument("--horizons", default=None, help="with --all-emitters: comma list of horizons in seconds")
    ap.add_argument("--memory-limit", default="3GB")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--step", type=int, default=100_000, help="blocks per range")
    ap.add_argument("--margin", type=int, default=15_000,
                    help="blocks read past the range end for forward prices (checked in seconds per range)")
    ap.add_argument("--clips", default="1,2,5", help="per-share markout clips, in cents, for the robust sums")
    ap.add_argument("--mid-day", type=int, default=None,
                    help="s7: last UTC day index of the first half (default: midpoint of the s2 store's days)")
    ap.add_argument("--from-block", type=int, default=None)
    ap.add_argument("--to-block", type=int, default=None, help="exclusive")
    args = ap.parse_args()

    clips = [int(c) for c in args.clips.split(",")]
    stores = ["t"] if args.all_emitters else [s.strip() for s in args.stores.split(",") if s.strip()]
    if not stores or any(s not in STORE_DIRS for s in stores) or ("t" in stores and not args.all_emitters):
        raise SystemExit("--stores takes s6, s7 or both")
    t_horizons = tuple(int(x) for x in args.horizons.split(",")) if args.horizons else HORIZONS
    exch = "" if args.all_emitters else "AND t.exchange IN ('v2_a','v2_b')"
    out = Path(args.out)
    for s in stores:
        for d in STORE_DIRS[s]:
            (out / d).mkdir(parents=True, exist_ok=True)
    tm_path = out / "token_map.parquet"
    if not tm_path.exists():
        raise SystemExit(f"{tm_path} missing: run scripts/58_asar_extract.py first")
    work = out / f"_work_markout_{'_'.join(stores)}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)

    con = duckdb.connect()
    con.execute(f"PRAGMA memory_limit='{args.memory_limit}'")
    con.execute(f"SET threads={args.threads}")
    con.execute("SET preserve_insertion_order=false")
    con.execute(f"SET temp_directory='{work.as_posix()}'")
    con.execute("SET max_temp_directory_size='30GB'")
    con.execute(f"""CREATE TEMP TABLE tm AS
        SELECT hash(token_id) tok, any_value(won) won, any_value(feeRate) feeRate, any_value(rho) rho
        FROM read_parquet('{tm_path.as_posix()}') GROUP BY 1""")

    mid = args.mid_day
    if "s7" in stores and mid is None:
        s2 = out / "s2_walletday"
        if not s2.exists():
            raise SystemExit("--mid-day is required when the s2 store is absent")
        d0, d1 = con.sql(f"SELECT min(day_idx), max(day_idx) FROM read_parquet('{(s2 / '*.parquet').as_posix()}')").fetchone()
        mid = (d0 + d1) // 2

    chunks = chunk_files()
    b0 = min(c[0] for c in chunks) if args.from_block is None else args.from_block
    b1 = max(c[1] for c in chunks) + 1 if args.to_block is None else args.to_block
    ranges = list(range(b0, b1, args.step))
    print(f"{len(chunks):,} chunk files; blocks {b0:,}..{b1:,}; {len(ranges)} ranges of {args.step:,} "
          f"+ {args.margin:,} margin; stores {stores}; first half through day {mid}", flush=True)

    t0 = time.time()
    for i, lo in enumerate(ranges):
        hi = min(lo + args.step, b1)
        tag = f"b{lo:09d}"
        todo = [s for s in stores if not all((out / d / f"{tag}.parquet").exists() for d in STORE_DIRS[s])]
        if not todo:
            continue
        horizons = sorted(set(HORIZONS if "s6" in todo else ()) | set(S7_HORIZONS if "s7" in todo else ())
                          | set(t_horizons if "t" in todo else ()))
        need_s = max([D + max(2 * D, 900) for D in horizons] + ([WIN_NEED_S] if "s7" in todo else []))
        top = hi + args.margin
        files = [p for a, b, p in chunks if b >= lo and a < top]
        if not files:
            continue
        flist = "[" + ",".join(f"'{p}'" for p in files) + "]"
        # same row filter as scripts/40 (price in (0,1), shares > 0), restricted to the two exchanges
        con.execute(f"""CREATE OR REPLACE TEMP TABLE f AS
            SELECT hash(t.token_id) tok, CAST(epoch(t.ts_utc) AS BIGINT) ts, t.maker, t.side,
                   t.price p, t.shares, t.usdc, t.is_taker_order AS is_tk, (t.block_number < {hi}) core
            FROM read_parquet({flist}, union_by_name=true) t
            WHERE t.event='OrderFilled' {exch}
              AND t.block_number >= {lo} AND t.block_number < {top}
              AND t.price > 0 AND t.price < 1 AND t.shares > 0
            QUALIFY row_number() OVER (PARTITION BY t.tx_hash, t.evt_index) = 1""")
        # one deterministic forward price per (token, second): the volume-weighted taker price
        con.execute("""CREATE OR REPLACE TEMP TABLE P AS
            SELECT tok, ts, sum(p * shares) / sum(shares) price FROM f WHERE is_tk GROUP BY tok, ts""")
        con.execute(f"""CREATE OR REPLACE TEMP TABLE M AS
            SELECT f.tok, f.ts, f.maker, f.side, f.p, f.shares, f.usdc, m.won, m.feeRate, m.rho,
                   CAST(floor(f.ts / 86400) AS INTEGER) day_idx, {PBIN} pbin,
                   CAST(round(coalesce(m.feeRate, 0) * 100) AS INTEGER) fr,
                   coalesce(m.feeRate, 0) * f.p * (1 - f.p) * f.shares fee
            FROM f LEFT JOIN tm m ON m.tok = f.tok WHERE NOT f.is_tk AND f.core""")
        if "s7" in todo:
            ks = ", ".join(f"({k})" for k in WIN_MINUTES)
            con.execute(f"""CREATE OR REPLACE TEMP TABLE W AS
                SELECT tok, mn - v.k AS m0, sum(num) / sum(den) price, sum(den) vol
                FROM (SELECT tok, CAST(floor(ts / 60) AS BIGINT) mn, sum(p * shares) num, sum(shares) den
                      FROM f WHERE is_tk GROUP BY 1, 2) t, (VALUES {ks}) v(k)
                GROUP BY 1, 2""")
        core_max, all_max = con.sql("SELECT max(ts) FILTER (WHERE core), max(ts) FROM f").fetchone()
        n_m = con.sql("SELECT count(*) FROM M").fetchone()[0]
        con.execute("DROP TABLE f")
        if not n_m:
            con.execute("DROP TABLE P; DROP TABLE M")
            continue
        if hi < b1 and all_max - core_max < need_s:
            raise SystemExit(f"range {lo}: forward margin covers {all_max - core_max} s < {need_s} s; raise --margin")

        if "s6" in todo:
            con.execute(f"""CREATE OR REPLACE TEMP TABLE agg AS
                SELECT maker wallet, day_idx, count(*) n, sum(usdc) usdc, sum(shares) shares,
                       sum(feeRate * p * (1-p) * shares) fee_equiv,
                       sum(rho * feeRate * p * (1-p) * shares) rebate_model,
                       sum(CASE WHEN won IS NOT NULL THEN usdc END) scored_usdc,
                       sum(usdc * ({OWN_Q} - {OWN_WIN})) ex_usdc,
                       sum(usdc * ({OWN_Q} - {OWN_WIN}) / sqrt({OWN_Q} * (1 - {OWN_Q}))) z_usdc,
                       sum(-{OWN_PNL}) loss
                FROM M GROUP BY 1, 2""")
        if "s7" in todo:
            con.execute(f"""CREATE OR REPLACE TEMP TABLE agg7 AS
                SELECT maker wallet, (day_idx % 2) par, (day_idx > {mid}) half, pbin, fr,
                       count(*) n, sum(shares) shares, sum(fee) fee
                FROM M GROUP BY ALL""")
        tot_rows = []
        for D in horizons:
            G = max(2 * D, 900)
            con.execute(f"""CREATE OR REPLACE TEMP TABLE mk AS
                SELECT m.maker wallet, m.day_idx, m.pbin, m.fr, m.shares, m.usdc, m.fee,
                       (CASE WHEN m.side='BUY' THEN (q.price - m.p) ELSE (m.p - q.price) END) mko,
                       (q.ts - m.ts) gap
                FROM (SELECT *, ts + {D} AS t_need FROM M) m
                ASOF LEFT JOIN P q ON m.tok = q.tok AND m.t_need <= q.ts""")
            ok = f"mko IS NOT NULL AND gap <= {D + G}"
            if "t" in todo:
                r = con.sql(f"""SELECT count(*), coalesce(sum(shares), 0), coalesce(sum(mko * shares), 0),
                                       coalesce(sum(mko), 0), coalesce(sum(CASE WHEN mko < -1e-9 THEN 1 ELSE 0 END), 0),
                                       coalesce(sum(gap), 0)
                                FROM mk WHERE {ok}""").fetchone()
                tot_rows.append((D, n_m, int(r[0]), float(r[1]), float(r[2]), float(r[3]), int(r[4]), float(r[5]),
                                 int(all_max - core_max)))
            if "s6" in todo and D in HORIZONS:
                cl = ", ".join(f"sum(greatest(least(mko, {c / 100}), -{c / 100}) * shares) dolw{c}_{D}, "
                               f"sum(greatest(least(mko, {c / 100}), -{c / 100}) * fee) fdolw{c}_{D}" for c in clips)
                con.execute(f"""CREATE OR REPLACE TEMP TABLE a{D} AS
                    SELECT wallet, day_idx, count(*) n_{D}, sum(shares) sh_{D}, sum(usdc) usdc_{D}, sum(fee) fee_{D},
                           sum(mko * shares) dol_{D}, {cl}
                    FROM mk WHERE {ok} GROUP BY 1, 2""")
                r = con.sql(f"""SELECT count(*), coalesce(sum(shares), 0), coalesce(sum(mko * shares), 0),
                                       coalesce(sum(mko), 0), coalesce(sum(CASE WHEN mko < -1e-9 THEN 1 ELSE 0 END), 0),
                                       coalesce(sum(gap), 0)
                                FROM mk WHERE {ok}""").fetchone()
                tot_rows.append((D, n_m, int(r[0]), float(r[1]), float(r[2]), float(r[3]), int(r[4]), float(r[5]),
                                 int(all_max - core_max)))
            if "s7" in todo and D in S7_HORIZONS:
                cl = ", ".join(f"sum(greatest(least(-mko, {c / 100}), -{c / 100}) * shares) advc{c}_sh_{D}, "
                               f"sum(greatest(least(-mko, {c / 100}), -{c / 100}) * fee) advc{c}_fee_{D}" for c in clips)
                con.execute(f"""CREATE OR REPLACE TEMP TABLE b{D} AS
                    SELECT wallet, (day_idx % 2) par, (day_idx > {mid}) half, pbin, fr,
                           count(*) n_{D}, sum(shares) sh_{D}, sum(fee) fee_{D},
                           sum(-mko * shares) adv_sh_{D}, sum(-mko * fee) adv_fee_{D}, {cl}
                    FROM mk WHERE {ok} GROUP BY ALL""")
            con.execute("DROP TABLE mk")
        if "s7" in todo:
            cl = ", ".join(f"sum(greatest(least(adv, {c / 100}), -{c / 100}) * shares * cover) advc{c}_sh_w, "
                           f"sum(greatest(least(adv, {c / 100}), -{c / 100}) * fee * cover) advc{c}_fee_w" for c in clips)
            con.execute(f"""CREATE OR REPLACE TEMP TABLE bw AS
                SELECT wallet, par, half, pbin, fr, count(*) n_w, sum(shares * cover) sh_w, sum(fee * cover) fee_w,
                       sum(fee) feefull_w, sum(adv * shares * cover) adv_sh_w, sum(adv * fee * cover) adv_fee_w, {cl}
                FROM (SELECT m.maker wallet, (m.day_idx % 2) par, (m.day_idx > {mid}) half, m.pbin, m.fr, m.shares, m.fee,
                             least(1.0, w.vol / m.shares) cover,
                             (CASE WHEN m.side='BUY' THEN (m.p - w.price) ELSE (w.price - m.p) END) adv
                      FROM M m JOIN W w ON w.tok = m.tok AND w.m0 = CAST(floor(m.ts / 60) AS BIGINT))
                GROUP BY ALL""")
            con.execute("DROP TABLE W")
        if "s6" in todo:
            joins = " ".join(f"LEFT JOIN a{D} USING (wallet, day_idx)" for D in HORIZONS)
            copy_out(con, f"SELECT * FROM agg {joins}", out / "s6_makerday" / f"{tag}.parquet")
            con.execute("CREATE OR REPLACE TEMP TABLE tot (horizon_s INTEGER, n_maker_fills BIGINT, cov BIGINT, "
                        "sum_sh DOUBLE, sum_dol DOUBLE, sum_mko DOUBLE, neg BIGINT, sum_gap DOUBLE, margin_s INTEGER)")
            con.executemany("INSERT INTO tot VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", tot_rows)
            copy_out(con, "SELECT * FROM tot", out / "s6_totals" / f"{tag}.parquet")
            for t in ["agg", "tot"] + [f"a{D}" for D in HORIZONS]:
                con.execute(f"DROP TABLE {t}")
        if "t" in todo:
            con.execute("CREATE OR REPLACE TEMP TABLE tot (horizon_s INTEGER, n_maker_fills BIGINT, cov BIGINT, "
                        "sum_sh DOUBLE, sum_dol DOUBLE, sum_mko DOUBLE, neg BIGINT, sum_gap DOUBLE, margin_s INTEGER)")
            con.executemany("INSERT INTO tot VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", tot_rows)
            copy_out(con, "SELECT * FROM tot", out / "s6_totals_all" / f"{tag}.parquet")
            con.execute("DROP TABLE tot")
        if "s7" in todo:
            joins = " ".join(f"LEFT JOIN b{D} USING (wallet, par, half, pbin, fr)" for D in S7_HORIZONS)
            copy_out(con, f"SELECT * FROM agg7 {joins} LEFT JOIN bw USING (wallet, par, half, pbin, fr)",
                     out / "s7_makerbin" / f"{tag}.parquet")
            for t in ["agg7", "bw"] + [f"b{D}" for D in S7_HORIZONS]:
                con.execute(f"DROP TABLE {t}")
        con.execute("DROP TABLE P; DROP TABLE M")
        el = time.time() - t0
        done = i + 1
        print(f"  [{done}/{len(ranges)}] blocks {lo:,}: maker fills {n_m:,} ({len(files)} files, margin "
              f"{all_max - core_max:,} s)  elapsed {el/60:.1f} min  eta {el/done*(len(ranges)-done)/60:.0f} min",
              flush=True)

    (out / f"markout_done_{'_'.join(stores)}.json").write_text(json.dumps(
        {"from_block": b0, "to_block": b1, "step": args.step, "margin": args.margin, "clips_cents": clips,
         "stores": stores, "mid_day": mid, "minutes": round((time.time() - t0) / 60, 1)}, indent=1))
    shutil.rmtree(work, ignore_errors=True)
    print("markout extract done", flush=True)
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
