"""Position histories of a group of accounts, replayed from its trade table.

For every (account, market) the trades are taken in time order and each one is labelled

  O  open: the position was flat;
  A  add: the trade goes in the direction of the position;
  R  reduce: the trade goes against the position and does not go beyond flat.

A trade that crosses through flat is split into an R that closes the old position and an O that opens the
new one. A position smaller than `EPS` shares counts as flat, which absorbs rounding in the share amounts.
An episode runs from a flat position to the next flat position and is numbered from 1 within the pair.

Positions are net exposure to the first outcome of the market, so a holder of the second outcome has a
negative quantity. The entry price of a position is the quantity-weighted mean price of the purchases (O and
A) of its episode so far; reductions do not change it.

Outputs, in the output directory:

  rows.parquet     the labelled trades, with the position before (q0) and after (q1), the episode, its
                   side and opening time, and the entry price before (cost0) and after (cost1) the trade
  eod.parquet      the state after the last trade of each day on which the pair traded
  entries.parquet  the first opening trade of every pair
"""
from __future__ import annotations

import time
from pathlib import Path

from . import AMOUNT_DECIMALS, connect, sql_path

EPS = 0.5                      # shares; a smaller position is flat
MISMATCH = 1.0                 # shares; tolerated gap between the replayed position and the plain sum


class PositionCheckError(RuntimeError):
    """The replayed final position of some pair differs from the signed sum of its trades."""


def replay(trades, out_dir, memory_limit="3500MB", threads=4, eps=EPS) -> dict:
    """Replay the trade table `trades` (parquet) into rows, eod and entries under `out_dir`.

    Raises `PositionCheckError` when the final position of any pair differs from the signed sum of its
    trades by more than `MISMATCH` shares, after the files are written."""
    o = Path(out_dir)
    o.mkdir(parents=True, exist_ok=True)
    f, od = sql_path(trades), sql_path(o)
    db = o / "w3.db"
    c = connect(db, memory_limit=memory_limit, threads=threads, keep_order=False,
                temp_directory=o / "_spill3", max_temp_gb=40)
    t = time.time()

    def log(*a):
        print(*a, round(time.time() - t), "s", flush=True)

    c.execute(f"""CREATE OR REPLACE TABLE pr AS
        SELECT wallet, cid, (row_number() OVER (ORDER BY wallet, cid))::INT pid
        FROM (SELECT DISTINCT wallet, cid FROM '{f}')""")
    c.execute(f"""CREATE OR REPLACE TABLE r1 AS
    SELECT *, coalesce(sum(dq) OVER (PARTITION BY pid ORDER BY k
                                     ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) q0raw
    FROM (SELECT p.pid, f.ts, f.rl, f.sgn*f.sh dq, f.pe, f.n_fills,
                 row_number() OVER (PARTITION BY p.pid ORDER BY f.ts, f.rl, f.sgn) k
          FROM '{f}' f JOIN pr p USING(wallet, cid))""")
    log("r1", c.sql("SELECT count(*) FROM r1").fetchone())
    c.execute("CREATE OR REPLACE TABLE psum AS SELECT pid, sum(dq) q FROM r1 GROUP BY 1")
    c.execute(f"""CREATE OR REPLACE TABLE r2 AS
    SELECT *, CASE WHEN q0=0 AND q1=0 THEN 'X' WHEN q0=0 THEN 'O' WHEN sign(dq)=sign(q0) THEN 'A'
                   WHEN q1=0 OR sign(q1)=sign(q0) THEN 'R' ELSE 'F' END typ
    FROM (SELECT * EXCLUDE(q0raw),
                 CASE WHEN abs(round(q0raw, {AMOUNT_DECIMALS}))<{eps} THEN 0 ELSE q0raw END q0,
                 CASE WHEN abs(round(q0raw+dq, {AMOUNT_DECIMALS}))<{eps} THEN 0 ELSE q0raw+dq END q1
          FROM r1)""")
    c.execute("DROP TABLE r1")
    log("r2", c.sql("SELECT typ, count(*) FROM r2 GROUP BY 1 ORDER BY 1").fetchall())
    # a trade through flat ('F') becomes a reduction to flat and an opening of the remainder
    c.execute("""CREATE OR REPLACE TABLE r3 AS
    SELECT pid,ts,rl,k, 0::TINYINT part, typ, abs(dq) qty, pe, q0, q1, n_fills
    FROM r2 WHERE typ IN ('O','A','R')
    UNION ALL SELECT pid,ts,rl,k, 0::TINYINT, 'R', abs(q0), pe, q0, 0, n_fills FROM r2 WHERE typ='F'
    UNION ALL SELECT pid,ts,rl,k, 1::TINYINT, 'O', abs(q1), pe, 0, q1, 0 FROM r2 WHERE typ='F'""")
    c.execute("DROP TABLE r2")
    before = "ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING"
    upto = "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW"
    buy_val = "sum(CASE WHEN typ IN ('O','A') THEN qty*pe END)"
    buy_qty = "sum(CASE WHEN typ IN ('O','A') THEN qty END)"
    c.execute(f"""CREATE OR REPLACE TABLE r4 AS
    SELECT pid, ts, rl, k, part, typ, qty, pe, q0, q1, n_fills, ep,
      first_value(sign(q1)) OVER e AS side, first_value(ts) OVER e AS t_open,
      {buy_val} OVER (PARTITION BY pid,ep ORDER BY k, part {before})
       / {buy_qty} OVER (PARTITION BY pid,ep ORDER BY k, part {before}) AS cost0,
      {buy_val} OVER (PARTITION BY pid,ep ORDER BY k, part {upto})
       / {buy_qty} OVER (PARTITION BY pid,ep ORDER BY k, part {upto}) AS cost1
    FROM (SELECT *, sum((typ='O')::INT) OVER (PARTITION BY pid ORDER BY k, part {upto}) ep FROM r3)
    WINDOW e AS (PARTITION BY pid,ep ORDER BY k, part {upto})""")
    c.execute("DROP TABLE r3")
    log("r4", c.sql("""SELECT count(*), count(*) FILTER (WHERE ep=0),
                       count(*) FILTER (WHERE typ<>'O' AND cost0 IS NULL),
                       count(*) FILTER (WHERE side=0) FROM r4""").fetchone())
    c.execute(f"""COPY (SELECT p.wallet, p.cid, r.ts, r.rl, r.k, r.part, r.typ, r.qty, r.pe, r.q0, r.q1,
                        r.n_fills, r.ep, r.side, r.t_open, r.cost0, r.cost1
       FROM r4 r JOIN pr p USING(pid) ORDER BY r.pid, r.k, r.part)
       TO '{od}/rows.parquet' (FORMAT PARQUET)""")
    c.execute(f"""COPY (SELECT p.wallet, p.cid, e.d, e.q, e.avgc, e.side, e.ep, e.t_open FROM (
         SELECT pid, (ts//86400)::INT d, arg_max(q1, k*2+part) q, arg_max(cost1, k*2+part) avgc,
                arg_max(side, k*2+part)::INT side, arg_max(ep, k*2+part)::INT ep,
                arg_max(t_open, k*2+part) t_open FROM r4 GROUP BY 1,2) e
       JOIN pr p USING(pid) ORDER BY e.pid, e.d) TO '{od}/eod.parquet' (FORMAT PARQUET)""")
    c.execute(f"""COPY (SELECT p.wallet, p.cid, r.ts, r.rl, r.side::INT side, r.pe, r.qty,
                        CASE WHEN r.side>0 THEN r.pe ELSE 1-r.pe END c_tok
       FROM r4 r JOIN pr p USING(pid) WHERE r.ep=1 AND r.typ='O' ORDER BY p.wallet, r.ts)
       TO '{od}/entries.parquet' (FORMAT PARQUET)""")
    n_eod = c.sql(f"SELECT count(*) FROM '{od}/eod.parquet'").fetchone()
    n_ent = c.sql(f"SELECT count(*), count(DISTINCT wallet) FROM '{od}/entries.parquet'").fetchone()
    log("written", n_eod, n_ent)
    # the replayed position must equal the plain sum of the signed trades
    chk = c.sql(f"""WITH b AS (SELECT pid, arg_max(q1, k*2+part) q FROM r4 GROUP BY 1)
     SELECT count(*), count(*) FILTER (WHERE abs(a.q - coalesce(b.q,0)) > {MISMATCH}),
            max(abs(a.q - coalesce(b.q,0))) FROM psum a LEFT JOIN b USING(pid)""").fetchone()
    log("check position vs sum: pairs, mismatches>1 share, max abs diff", chk)
    types = c.sql("SELECT typ, rl, count(*), sum(qty) FROM r4 GROUP BY 1,2 ORDER BY 1,2").fetchall()
    log("types", types)
    c.close()
    for p in (db, Path(str(db) + ".wal")):
        if p.exists():
            p.unlink()
    if chk[1]:
        raise PositionCheckError(f"{chk[1]} of {chk[0]} pairs: replayed position differs from the "
                                 f"sum of trades (largest gap {chk[2]} shares)")
    return {"pairs": chk[0], "mismatches": chk[1], "max_abs_diff": chk[2],
            "position_days": n_eod[0], "entries": n_ent[0], "accounts": n_ent[1]}
