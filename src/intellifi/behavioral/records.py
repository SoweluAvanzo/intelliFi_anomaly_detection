"""From the two records of fills to the tables the behavioural tests read.

Both records are brought to the same layout inside a record directory:

  mk.parquet        one row per market: name, category, labels of the two outcomes, winning label, status,
                    first and last trade, last trade at a price between 0.05 and 0.95 (`t_unc`), last price
  px.parquet        last price of the first outcome of every market on every day it traded: in the first
                    record the median price of the fills of the last traded second, in the second record
                    the price of the last fill in the order of the chain
  f/k=<K>/*.parquet the trade table in pieces, split into `N_CLASSES` groups of accounts

A row of the trade table is (wallet, cid, ts, rl, sgn, sh, pe, n_fills): an account, a market, a second,
the role ('T' when the account's own order took liquidity, 'M' when its resting order was filled), the
direction of the change in its exposure to the first outcome (+1 or -1), the shares, the mean price of the
first outcome, and the number of fills behind the row. Buying the second outcome at q is selling the first
at 1 - q, so every quantity is exposure to the first outcome.

First record: the public archive of binary markets (`daily_aligned`), one row per resting order filled with
the taking account attached. Two limits of that archive matter downstream. In markets that charge a fee the
buyer receives its shares net of a fee taken in shares, and the archive stores the shares before the fee
(`v1_fee_markets` lists those markets). One calendar day, 30 September 2025, is absent (`GAP_DAY`).

Second record: the fills on the two exchange contracts used after the migration of 28 April 2026. An
on-chain match is one row per resting order filled plus one summary row for the taking order; only the
resting-order rows are read, and the taker receives the opposite exposure at the same price. Log entries
stored twice are removed by transaction hash and log index. The record keeps binary markets that are not
part of a multi-outcome group and, when the first record's market table is given, did not trade in it.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import time
from pathlib import Path

from . import N_CLASSES, PRICE_DECIMALS, connect, sql_path

# fills of the archive that are usable: a price and an amount, a direction, and two different accounts
OK_V1 = ("price>0 AND price<1 AND usdc_amount>0 AND p_event>0 AND p_event<1 "
         "AND taker_direction IN ('BUY','SELL') AND lower(taker)<>lower(maker)")
CHUNK_BYTES = 300e6                 # daily files are read in groups of about this size
V2_WINDOW = 100_000                 # blocks per extraction window of the second record
V2_EXCHANGES = ("v2_a", "v2_b")
GAP_DAY = 20361                     # 2025-09-30, absent from the archive (days since 1970-01-01)
GAP_T0, GAP_T1 = 1759190400, 1759276800      # that day's first second, and the next day's

# the eight categories of the second record, assigned from the venue's tags in this order
V2_CATEGORIES = (
    ("Price Action", ("Up or Down",)),
    ("Sports", ("Sports", "Soccer", "Tennis", "Esports", "MLB", "NBA", "NFL", "NHL", "baseball", "Golf",
                "Cricket", "Basketball", "Table Tennis", "UFC", "Boxing", "Formula 1")),
    ("Crypto", ("Crypto", "Crypto Prices", "Bitcoin", "Ethereum", "Solana", "XRP")),
    ("Politics", ("Politics", "Elections", "Global Elections", "US Election", "Geopolitics", "World",
                  "Trump")),
    ("Finance", ("Finance", "Equities", "Stocks", "Earnings", "Economy", "Business", "Fed")),
    ("Culture", ("Culture", "Movies", "Music", "Celebrities", "Pop Culture", "Awards")),
    ("Sci-Tech", ("Tech", "Science", "AI", "SpaceX", "OpenAI")),
)


def _connect(db, spill, memory_limit, threads, spill_gb=30):
    return connect(db, memory_limit=memory_limit, threads=threads, keep_order=False,
                   temp_directory=spill, max_temp_gb=spill_gb)


def _cleanup(*paths):
    for p in paths:
        p = Path(p)
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            for q in (p, Path(str(p) + ".wal")):
                if q.exists():
                    q.unlink()


def _read_marker(mark: Path) -> list[str] | None:
    """Fields of the marker of a finished chunk or window; None when it is absent or was cut short (a marker
    that a power cut left empty counts as not written, so the chunk is extracted again)."""
    try:
        got = mark.read_text().split()
        int(got[0]), int(got[1])
    except (OSError, ValueError, IndexError):
        return None
    return got


def _archive_files(archive_dir) -> list[str]:
    files = sorted(glob.glob(f"{archive_dir}/daily_aligned/*.parquet"))
    if not files:
        raise FileNotFoundError(f"no daily files under {archive_dir}/daily_aligned")
    return files


def _file_list(files) -> str:
    return "read_parquet([" + ",".join(f"'{sql_path(f)}'" for f in files) + "])"


# ---------------------------------------------------------------------------------------------- first record
def v1_market_tables(archive_dir, out_dir, memory_limit="3GB", threads=4) -> dict:
    """Market table and daily prices of the first record (`mk.parquet`, `px.parquet` in `out_dir`)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    src = _file_list(_archive_files(archive_dir))
    c = _connect(out / "w.db", out / "_spill", memory_limit, threads, spill_gb=35)
    t = time.time()
    # The archive has no order of the fills inside a second, so "the last price" of a market on a day is
    # the median price of the fills of its last traded second. On three sampled days about one market-day
    # in five had more than one price in that second, 0.01 to 0.02 apart on average.
    c.execute(f"""CREATE OR REPLACE TABLE px AS
      WITH l AS (SELECT condition_id cid, (block_timestamp // 86400)::INT d, max(block_timestamp) t
                 FROM {src} WHERE {OK_V1} GROUP BY 1,2)
      SELECT l.cid, l.d, median(a.p_event) p
      FROM {src} a JOIN l ON a.condition_id=l.cid AND a.block_timestamp=l.t
      WHERE {OK_V1} GROUP BY 1,2""")
    n_px = c.sql("SELECT count(*) FROM px").fetchone()[0]
    print("px", n_px, round(time.time() - t), "s", flush=True)
    c.execute(f"""CREATE OR REPLACE TABLE mk AS
    WITH a AS (SELECT condition_id cid, any_value(market_slug) slug, any_value(category) category,
      any_value(category_refined) cat2, count(DISTINCT category) ncat,
      max(CASE WHEN outcome_seq=1 THEN outcome_label END) lab1,
      max(CASE WHEN outcome_seq=2 THEN outcome_label END) lab2,
      any_value(winning_outcome_label) win_lab, count(DISTINCT winning_outcome_label) nwin,
      any_value(resolution_status) status,
      max(epoch(resolved_at))::BIGINT t_res, max(epoch(close_at))::BIGINT t_close,
      min(epoch(opens_at))::BIGINT t_open,
      min(block_timestamp) t_first, max(block_timestamp) t_last,
      max(block_timestamp) FILTER (WHERE round(p_event, {PRICE_DECIMALS}) BETWEEN 0.05 AND 0.95) t_unc,
      count(*) n_fills, sum(usdc_amount) usd,
      min(outcome_seq) seq_min, max(outcome_seq) seq_max, max(neg_risk) neg_risk
      FROM {src} WHERE {OK_V1} GROUP BY 1)
    SELECT a.* EXCLUDE (seq_min, seq_max, neg_risk), l.p_last, a.seq_min, a.seq_max, a.neg_risk
    FROM a JOIN (SELECT cid, arg_max(p, d) p_last FROM px GROUP BY 1) l USING(cid)""")
    n_mk, n_fills, n_res, n_cat2, n_win2 = c.sql(
        "SELECT count(*), sum(n_fills), sum((status='resolved')::INT), sum((ncat>1)::INT), "
        "sum((nwin>1)::INT) FROM mk").fetchone()
    print("mk", (n_mk, n_fills, n_res, n_cat2, n_win2), round(time.time() - t), "s", flush=True)
    c.execute(f"COPY mk TO '{sql_path(out / 'mk.parquet')}' (FORMAT PARQUET)")
    c.execute(f"COPY (SELECT * FROM px ORDER BY cid, d) TO '{sql_path(out / 'px.parquet')}' "
              "(FORMAT PARQUET)")
    c.close()
    _cleanup(out / "w.db", out / "_spill")
    return {"markets": n_mk, "fills": n_fills, "resolved": n_res, "market_days": n_px,
            "markets_with_two_categories": n_cat2, "markets_with_two_winners": n_win2}


def v1_fee_markets(archive_dir, out, memory_limit="3GB", threads=4) -> dict:
    """Per market of the first record: fills, and fills made while the market charged a taker fee.

    Columns: cid, n, n_fee, t_fee0 (first fee-charging fill), t_first, t_last, maxfee. All rows of the
    archive are counted, without the usability filter, so that a market with any fee-charging fill is
    listed."""
    src = _file_list(_archive_files(archive_dir))
    c = connect(memory_limit=memory_limit, threads=threads, keep_order=False)
    c.execute(f"""COPY (SELECT condition_id cid, count(*) n,
        count(*) FILTER (WHERE taker_base_fee>0) n_fee,
        min(block_timestamp) FILTER (WHERE taker_base_fee>0) t_fee0,
        min(block_timestamp) t_first, max(block_timestamp) t_last, max(taker_base_fee) maxfee
      FROM {src} GROUP BY 1) TO '{sql_path(out)}' (FORMAT PARQUET)""")
    n_mk, n_fee_mk, n, n_fee = c.sql(
        f"SELECT count(*), count(*) FILTER (WHERE n_fee>0), sum(n), sum(n_fee) "
        f"FROM '{sql_path(out)}'").fetchone()
    print("markets, with a fee-charging fill, fills, fee-charging fills:", (n_mk, n_fee_mk, n, n_fee),
          flush=True)
    return {"markets": n_mk, "fee_markets": n_fee_mk, "fills": n, "fee_fills": n_fee}


def v1_chunks(files, chunk_bytes=CHUNK_BYTES) -> list[list[str]]:
    """Whole daily files grouped into chunks of about `chunk_bytes`, in date order."""
    chunks, cur, sz = [], [], 0
    for f in files:
        s = os.path.getsize(f)
        if cur and sz + s > chunk_bytes:
            chunks.append(cur)
            cur, sz = [], 0
        cur.append(f)
        sz += s
    if cur:
        chunks.append(cur)
    return chunks


def v1_trades(archive_dir, out_dir, memory_limit="6GB", threads=8) -> dict:
    """Trade table of every account of the first record, in pieces under `out_dir`/f/k=<K>.

    The archive is read once, chunk by chunk; a finished chunk leaves a marker in `out_dir`/_done, so an
    interrupted run resumes at the first unfinished chunk. The pieces of a group are joined by
    `consolidate`, which re-aggregates on the row key, so the result does not depend on the chunking."""
    out = Path(out_dir)
    (out / "f").mkdir(parents=True, exist_ok=True)
    (out / "_done").mkdir(parents=True, exist_ok=True)
    files = _archive_files(archive_dir)
    chunks = v1_chunks(files)
    c = _connect(out / "x.db", out / "_spillx", memory_limit, threads)
    t = time.time()
    tot_rows = tot_fills = 0
    print(f"{len(files)} daily files in {len(chunks)} chunks", flush=True)
    for i, ch in enumerate(chunks):
        mark = out / "_done" / f"{i:04d}"
        ident = [os.path.basename(ch[0]), os.path.basename(ch[-1]), str(len(ch))]
        got = _read_marker(mark)
        if got is not None:
            if got[2:] and got[2:] != ident:
                raise RuntimeError(
                    f"chunk {i} was extracted from the files {' '.join(got[2:])} and is now "
                    f"{' '.join(ident)}: the archive changed, remove {out}/f and {out}/_done and extract again")
            tot_rows += int(got[0])
            tot_fills += int(got[1])
            continue
        src = _file_list(ch)
        c.execute(f"""CREATE OR REPLACE TABLE x AS
          SELECT lower(taker) wallet, condition_id cid, block_timestamp ts, 'T' rl, D::INT sgn,
                 sum(usdc_amount/price) sh,
                 sum(usdc_amount/price*p_event)/sum(usdc_amount/price) pe, count(*) n_fills
          FROM {src} WHERE {OK_V1} GROUP BY 1,2,3,5
          UNION ALL
          SELECT lower(maker), condition_id, block_timestamp, 'M', (-D)::INT, sum(usdc_amount/price),
                 sum(usdc_amount/price*p_event)/sum(usdc_amount/price), count(*)
          FROM {src} WHERE {OK_V1} GROUP BY 1,2,3,5""")
        r, n = c.sql("SELECT count(*), coalesce(sum(n_fills), 0) FROM x").fetchone()
        if r:
            c.execute(f"""COPY (SELECT *, (hash(wallet)%{N_CLASSES})::INT k FROM x)
                TO '{sql_path(out / 'f')}' (FORMAT PARQUET, PARTITION_BY (k),
                FILENAME_PATTERN 'c{i:04d}_{{i}}', OVERWRITE_OR_IGNORE true)""")
        mark.write_text(f"{r} {n} {' '.join(ident)}")
        tot_rows += r
        tot_fills += n
        print(f"chunk {i+1}/{len(chunks)} {os.path.basename(ch[0])[:10]}.."
              f"{os.path.basename(ch[-1])[:10]} rows {r:,} | total rows {tot_rows:,} "
              f"fill-sides {tot_fills:,} | {round(time.time()-t)} s", flush=True)
    c.execute("DROP TABLE IF EXISTS x")
    c.close()
    _cleanup(out / "x.db", out / "_spillx")
    print(f"DONE rows {tot_rows:,}; fill-sides {tot_fills:,} "
          f"(twice the number of fills: {tot_fills//2:,})", flush=True)
    return {"rows": int(tot_rows), "fill_sides": int(tot_fills), "chunks": len(chunks)}


# --------------------------------------------------------------------------------------------- second record
def v2_windows(tape_dir, window=V2_WINDOW):
    """Chunk files of the tape as (first block, last block, path), the first block of the tape and the
    number of windows of `window` blocks that cover it."""
    rng = sorted((int(m.group(1)), int(m.group(2)), d + "/part.parquet")
                 for d in glob.glob(f"{tape_dir}/blocks=*")
                 for m in [re.search(r"blocks=(\d+)-(\d+)", d)] if m)
    if not rng:
        raise FileNotFoundError(f"no chunk directories under {tape_dir}")
    lo0 = min(a for a, _, _ in rng)
    hi1 = max(b for _, b, _ in rng)
    return rng, lo0, hi1, (hi1 - lo0) // window + 1


def v2_tokens_sql(conditions, exclude_mk=None) -> str:
    """SQL of the token table of the second record (token_id, cid, oi): the two tokens of every binary
    market of the registry `conditions` that is not part of a multi-outcome group and is not in the market
    table `exclude_mk`; `oi` is 0 for the first outcome."""
    excl = (f"AND condition_id NOT IN (SELECT cid FROM '{sql_path(exclude_mk)}')"
            if exclude_mk else "")
    return f"""WITH k AS (SELECT * FROM '{sql_path(conditions)}' WHERE NOT neg_risk AND outcome_slot_count=2
                 AND token0 IS NOT NULL AND token1 IS NOT NULL {excl})
      SELECT token0 token_id, condition_id cid, 0 oi FROM k
      UNION ALL SELECT token1, condition_id, 1 FROM k"""


def v2_fills_sql(src, lo, hi) -> str:
    """SQL of the usable fills of the second record in the blocks `lo` (included) to `hi` (excluded) of the
    tape files `src`, for the tokens of a table `tok` (`v2_tokens_sql`).

    One row per resting order filled: maker (the account whose order rested), taker (the account that sent
    the order), cid, ts, o (position of the log entry in the chain), ms (direction of the change in the
    maker's exposure to the first outcome; the taker's is the opposite), pe (price of the first outcome),
    sh (shares), usdc. A log entry stored twice is read once."""
    exch = ",".join(f"'{e}'" for e in V2_EXCHANGES)
    return f"""SELECT lower(r.maker) maker, lower(r.taker) taker, t.cid, r.ts, r.blk * 100000 + r.evt o,
                 (CASE WHEN (r.side='BUY') = (t.oi=0) THEN 1 ELSE -1 END)::INT ms,
                 CASE WHEN t.oi=0 THEN r.price ELSE 1-r.price END pe, r.shares sh, r.usdc
          FROM (SELECT DISTINCT ON (tx_hash, evt_index) maker, taker, side, token_id, usdc, shares,
                       price, epoch(ts_utc)::BIGINT ts, block_number blk, evt_index evt
                FROM {src} WHERE exchange IN ({exch}) AND event='OrderFilled'
                  AND NOT is_taker_order AND block_number >= {lo} AND block_number < {hi}) r
          JOIN tok t USING(token_id)
          WHERE r.price>0 AND r.price<1 AND r.usdc>0 AND r.shares>0
            AND lower(r.maker)<>lower(r.taker)"""


def v2_trades(tape_dir, conditions, out_dir, exclude_mk=None, w0=None, w1=None,
              memory_limit="6GB", threads=8, window=V2_WINDOW) -> dict:
    """Trade table of the second record for the windows `w0`..`w1`, in pieces under `out_dir`/f/k=<K>,
    with the per-window market summaries under `out_dir`/_mk that `v2_market_tables` joins.

    `conditions` is the registry of markets with the two token ids of each; `exclude_mk` is a market table
    whose markets are left out (the first record's). A finished window leaves a marker in `out_dir`/_done.
    Window ranges can run side by side: each process keeps its scratch files under its own name."""
    out = Path(out_dir)
    for sub in ("f", "_done", "_mk"):
        (out / sub).mkdir(parents=True, exist_ok=True)
    rng, lo0, hi1, nw = v2_windows(tape_dir, window)
    w0 = 0 if w0 is None else max(0, w0)
    w1 = nw - 1 if w1 is None else min(w1, nw - 1)
    c = _connect(out / f"x_{w0}.db", out / f"_spillx_{w0}", memory_limit, threads)
    c.execute(f"CREATE OR REPLACE TABLE tok AS {v2_tokens_sql(conditions, exclude_mk)}")
    n_tok = c.sql("SELECT count(*) FROM tok").fetchone()[0]
    t = time.time()
    print(f"{len(rng)} chunk files, blocks {lo0}-{hi1}, {nw} windows of {window} blocks; "
          f"tokens {n_tok:,}", flush=True)
    tot = 0
    for i in range(w0, w1 + 1):
        mark = out / "_done" / f"{i:04d}"
        lo, hi = lo0 + i * window, lo0 + (i + 1) * window
        end = min(hi, hi1 + 1)              # one past the last block of the window that the tape holds
        got = _read_marker(mark)
        if got is not None:
            if got[2:] and got[2:] != [str(lo), str(end)]:
                raise RuntimeError(
                    f"window {i} was extracted for the blocks {got[2]} to {got[3]} and is now {lo} to {end}: "
                    f"the tape changed, remove {out}/f, {out}/_mk and {out}/_done and extract again")
            tot += int(got[0])
            continue
        files = [p for a, b, p in rng if b >= lo and a < hi]
        if not files:
            mark.write_text(f"0 0 {lo} {end}")
            continue
        c.execute(f"CREATE OR REPLACE TABLE r AS {v2_fills_sql(_file_list(files), lo, hi)}")
        n = c.sql("SELECT count(*) FROM r").fetchone()[0]
        if n:
            c.execute(f"""COPY (SELECT *, (hash(wallet)%{N_CLASSES})::INT k FROM (
                SELECT taker wallet, cid, ts, 'T' rl, (-ms)::INT sgn, sum(sh) sh,
                       sum(sh*pe)/sum(sh) pe, count(*) n_fills FROM r GROUP BY 1,2,3,5
                UNION ALL
                SELECT maker, cid, ts, 'M', ms, sum(sh), sum(sh*pe)/sum(sh), count(*)
                FROM r GROUP BY 1,2,3,5))
              TO '{sql_path(out / 'f')}' (FORMAT PARQUET, PARTITION_BY (k),
              FILENAME_PATTERN 'w{i:04d}_{{i}}', OVERWRITE_OR_IGNORE true)""")
            c.execute(f"""COPY (SELECT cid, (ts//86400)::INT d, min(ts) t_first, max(ts) t_last,
                    max(ts) FILTER (WHERE round(pe, {PRICE_DECIMALS}) BETWEEN 0.05 AND 0.95) t_unc,
                    count(*) n_fills,
                    sum(usdc) usd, arg_max(pe, o) p, max(o) o FROM r GROUP BY 1,2)
                TO '{sql_path(out / '_mk' / f'w{i:04d}.parquet')}' (FORMAT PARQUET)""")
        mark.write_text(f"{n} {len(files)} {lo} {end}")
        tot += n
        print(f"window {i+1}/{nw} blocks {lo}-{hi} files {len(files)} fills {n:,} | total {tot:,} "
              f"| {round(time.time()-t)} s", flush=True)
    c.execute("DROP TABLE IF EXISTS r")
    c.close()
    _cleanup(out / f"x_{w0}.db", out / f"_spillx_{w0}")
    done = len(list((out / "_done").glob("[0-9]*")))
    return {"fills": int(tot), "windows": nw, "windows_done": done}


def v2_category_sql() -> str:
    """SQL expression of the category of a market from its list of tags (column `tags`)."""
    def has(tags):
        return "(" + " OR ".join(f"list_contains(tags, '{x}')" for x in tags) + ")"

    whens = "\n".join(f"    WHEN {has(tags)} THEN '{name}'" for name, tags in V2_CATEGORIES)
    return f"CASE\n    WHEN tags IS NULL THEN 'Other'\n{whens}\n    ELSE 'Other' END"


def v2_market_tables(out_dir, conditions, clob_tokens, tape_dir=None, window=V2_WINDOW) -> dict:
    """Market table and daily prices of the second record from the per-window summaries.

    Writes `px.parquet`, `mk_raw.parquet` (with the venue's tags) and `mk.parquet` (with the category).
    The two outcomes are labelled 'A' and 'B' in the order of their token ids in the registry. With
    `tape_dir` given, refuses to run unless every window of the tape has been extracted."""
    out = Path(out_dir)
    if tape_dir is not None:
        nw = v2_windows(tape_dir, window)[3]
        done = len(list((out / "_done").glob("[0-9]*")))
        if done != nw:
            raise RuntimeError(f"{done} of {nw} windows extracted; the market tables need all of them")
    mkw = sql_path(out / "_mk" / "*.parquet")
    c = connect(memory_limit="4GB", threads=6, keep_order=False)
    c.execute(f"""COPY (SELECT cid, d, arg_max(p, o) p FROM read_parquet('{mkw}')
                 GROUP BY 1,2 ORDER BY 1,2) TO '{sql_path(out / 'px.parquet')}' (FORMAT PARQUET)""")
    raw = sql_path(out / "mk_raw.parquet")
    c.execute(f"""COPY (
      WITH a AS (SELECT cid, min(t_first) t_first, max(t_last) t_last, max(t_unc) t_unc,
                        sum(n_fills)::BIGINT n_fills, sum(usd) usd, arg_max(p, o) p_last
                 FROM read_parquet('{mkw}') GROUP BY 1),
           s AS (SELECT condition_id cid, any_value(market_slug) slug, any_value(tags) tags
                 FROM '{sql_path(clob_tokens)}' GROUP BY 1)
      SELECT a.cid, s.slug, s.tags, 'A' lab1, 'B' lab2,
             CASE k.winning_outcome_index WHEN 0 THEN 'A' WHEN 1 THEN 'B' END win_lab,
             CASE WHEN k.winning_outcome_index IS NULL THEN 'open' ELSE 'resolved' END status,
             epoch(k.resolved_ts_utc)::BIGINT t_res,
             a.t_first, a.t_last, a.t_unc, a.n_fills, a.usd, a.p_last
      FROM a JOIN '{sql_path(conditions)}' k ON k.condition_id=a.cid LEFT JOIN s USING(cid))
      TO '{raw}' (FORMAT PARQUET)""")
    mk = sql_path(out / "mk.parquet")
    c.execute(f"""COPY (SELECT * EXCLUDE(tags), cat2 AS category FROM (
        SELECT cid, slug, tags, {v2_category_sql()} cat2, lab1, lab2, win_lab, status, t_res, t_first,
               t_last, t_unc, n_fills, usd, p_last FROM '{raw}')) TO '{mk}' (FORMAT PARQUET)""")
    n_mk, n_fills, n_res, n_noslug = c.sql(
        f"SELECT count(*), sum(n_fills), count(*) FILTER (WHERE status='resolved'), "
        f"count(*) FILTER (WHERE slug IS NULL) FROM '{mk}'").fetchone()
    print("markets, fills, resolved, without a name:", (n_mk, n_fills, n_res, n_noslug), flush=True)
    print(c.sql(f"SELECT cat2, count(*) n, sum(n_fills) fills, "
                f"count(*) FILTER (WHERE status='resolved') resolved FROM '{mk}' "
                "GROUP BY 1 ORDER BY 3 DESC").fetchall())
    print("winner label against the last price (resolved):",
          c.sql(f"SELECT win_lab, count(*), avg(p_last), avg((p_last>0.5)::INT) FROM '{mk}' "
                "WHERE status='resolved' GROUP BY 1 ORDER BY 1").fetchall())
    return {"markets": n_mk, "fills": n_fills, "resolved": n_res, "markets_without_a_name": n_noslug}


# ------------------------------------------------------------------------------------------------ both records
def consolidate(chunk_dir, out, memory_limit="4GB", threads=4) -> tuple:
    """Trade table of one group of accounts from its pieces, sorted by account and market.

    Rows are re-aggregated on (wallet, cid, ts, rl, sgn), so an order whose fills fell in two pieces is one
    row and the result does not depend on how the record was cut."""
    c = _connect(str(out) + ".db", str(out) + ".spill", memory_limit, threads)
    c.execute(f"""COPY (SELECT wallet, cid, ts, rl, sgn, sum(sh) sh, sum(sh*pe)/sum(sh) pe,
                        sum(n_fills)::BIGINT n_fills
                 FROM read_parquet('{sql_path(chunk_dir)}/*.parquet') GROUP BY 1,2,3,4,5
                 ORDER BY 1,2,3,4,5) TO '{sql_path(out)}' (FORMAT PARQUET)""")
    res = c.sql(f"SELECT count(*), count(DISTINCT wallet), sum(n_fills) FROM '{sql_path(out)}'"
                ).fetchone()
    c.close()
    _cleanup(str(out) + ".db", str(out) + ".spill")
    print(res)
    return res


def data_end(mk) -> int:
    """Time of the last fill of a record, from its market table."""
    return int(connect().sql(f"SELECT max(t_last) FROM '{sql_path(mk)}'").fetchone()[0])
