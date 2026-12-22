"""Per-account behaviour signals, from the trade table of a group of accounts.

Timing signals use only the trades an account initiated (role 'T'). A fill of a resting order happens when
somebody else acts, so it says nothing about when the owner is at the keyboard. An "own order" is one
(account, market, second): an order filled against several resting orders is one event.

`account_signals` columns:

  n_rows, fills, n_mk_rows, days_any, n_mkts, t0, t1   size of the account's history, both roles
  n_tk, tk_days                                         own orders, and days with at least one
  fastx, fast2    share of own orders within 2 seconds of the previous own order in a different market,
                  and in any market
  round_usd       share of own orders of at least one dollar whose amount is a whole number of dollars,
                  on either outcome; n_round_base is the number of such orders
  tk_day_max, tk_day_p90, tk_day_mean                   own orders per active day
  multi           share of seconds with own orders in two or more markets
  quiet6          smallest share of own orders falling in any six consecutive hours of the day (UTC,
                  circular); quiet_h0 is the first hour of that window, the earliest when several tie
  mk_mdays, mk_two_mdays, mk_breadth_max, mk_breadth_p90, mk_days
                  resting side: market-days with fills, market-days with fills on both sides, markets
                  filled in a day

`anchors` measures behaviour that cannot be produced by hand (see `classify.CERTAIN_SQL`).

No outcome variable (profit, selling of positions in gain or in loss) enters any signal.
"""
from __future__ import annotations

import time
from pathlib import Path

from . import AMOUNT_DECIMALS, connect, sql_path

EVEN_WEEKS = "(ts//604800)%2=0"          # row filters for the two half-samples of the stability check
ODD_WEEKS = "(ts//604800)%2=1"


def _connect(out, memory_limit, threads):
    return connect(str(out) + ".db", memory_limit=memory_limit, threads=threads, keep_order=False,
                   temp_directory=str(out) + ".spill", max_temp_gb=30)


def _close(c, out):
    c.close()
    for p in (Path(str(out) + ".db"), Path(str(out) + ".db.wal")):
        if p.exists():
            p.unlink()


def account_signals(trades, out, where="TRUE", memory_limit="3GB", threads=3) -> tuple:
    """Signal table of the accounts in `trades`, restricted to the rows that satisfy `where`."""
    c = _connect(out, memory_limit, threads)
    t = time.time()

    def log(m):
        print(m, round(time.time() - t), "s", flush=True)

    c.execute(f"CREATE OR REPLACE VIEW f AS SELECT * FROM '{sql_path(trades)}' WHERE {where}")
    # own orders: one per (account, market, second)
    c.execute("""CREATE OR REPLACE TABLE te AS
                 SELECT wallet, cid, ts, sum(sh) sh, sum(sh*pe)/sum(sh) pe, sum(sgn*sh) dq
                 FROM f WHERE rl='T' GROUP BY 1,2,3""")
    log("te")
    c.execute("""CREATE OR REPLACE TABLE a_all AS
       SELECT wallet, count(*) n_rows, sum(n_fills) fills, count(*) FILTER (WHERE rl='M') n_mk_rows,
              count(DISTINCT ts//86400) days_any, count(DISTINCT cid) n_mkts, min(ts) t0, max(ts) t1
       FROM f GROUP BY 1""")
    log("a_all")
    # u1, u2: the dollars paid if the order was for the first outcome, and if it was for the second
    c.execute(f"""CREATE OR REPLACE TABLE a_tk AS
    WITH e AS (SELECT *, lag(ts) OVER w pts, lag(cid) OVER w pcid,
                      round(sh*pe, {AMOUNT_DECIMALS}) u1, round(sh*(1-pe), {AMOUNT_DECIMALS}) u2 FROM te
               WINDOW w AS (PARTITION BY wallet ORDER BY ts, cid))
    SELECT e.wallet, count(*) n_tk, count(DISTINCT e.ts//86400) tk_days,
      avg(((e.ts - e.pts) <= 2 AND e.cid <> e.pcid)::INT) fastx,
      avg(((e.ts - e.pts) <= 2)::INT) fast2,
      avg(CASE WHEN least(abs(u1-round(u1)), abs(u2-round(u2))) < 0.011
               THEN 1.0 ELSE 0.0 END) FILTER (WHERE greatest(u1, u2) >= 1) round_usd,
      count(*) FILTER (WHERE greatest(u1, u2) >= 1) n_round_base
    FROM e GROUP BY 1""")
    log("a_tk")
    c.execute("""CREATE OR REPLACE TABLE a_day AS
       SELECT wallet, max(n) tk_day_max, quantile_cont(n, 0.9) tk_day_p90, avg(n) tk_day_mean
       FROM (SELECT wallet, ts//86400 d, count(*) n FROM te GROUP BY 1,2) GROUP BY 1""")
    log("a_day")
    c.execute("""CREATE OR REPLACE TABLE a_multi AS SELECT wallet, avg((k>=2)::INT) multi
       FROM (SELECT wallet, ts, count(DISTINCT cid) k FROM te GROUP BY 1,2) GROUP BY 1""")
    log("a_multi")
    # an hour h belongs to the six windows that start at h, h-1, ..., h-5 (mod 24); an account that
    # leaves one of the 24 windows empty has a quiet share of zero
    c.execute("""CREATE OR REPLACE TABLE a_rest AS
    WITH hours AS (SELECT wallet, ((ts%86400)//3600)::INT h, count(*) n FROM te GROUP BY 1,2),
    tot AS (SELECT wallet, sum(n) tot FROM hours GROUP BY 1),
    w6 AS (SELECT wallet, (h - k + 24) % 24 h0, sum(n) n6
           FROM hours, (SELECT unnest(range(6)) k) GROUP BY 1,2)
    SELECT tot.wallet,
           (CASE WHEN count(w6.h0) < 24 THEN 0 ELSE min(w6.n6) END) * 1.0 / any_value(tot.tot) quiet6,
           CASE WHEN count(w6.h0) < 24 THEN NULL ELSE arg_min(w6.h0, w6.n6 * 24 + w6.h0) END quiet_h0
    FROM tot LEFT JOIN w6 USING(wallet) GROUP BY tot.wallet""")
    log("a_rest")
    c.execute("""CREATE OR REPLACE TABLE a_mk AS
    WITH md AS (SELECT wallet, cid, ts//86400 d, max((sgn>0)::INT) b, max((sgn<0)::INT) s, count(*) n
                FROM f WHERE rl='M' GROUP BY 1,2,3),
    dd AS (SELECT wallet, d, count(*) mkts, sum(b*s) two FROM md GROUP BY 1,2)
    SELECT wallet, sum(mkts) mk_mdays, sum(two) mk_two_mdays, max(mkts) mk_breadth_max,
           quantile_cont(mkts,0.9) mk_breadth_p90, count(*) mk_days FROM dd GROUP BY 1""")
    log("a_mk")
    c.execute(f"""COPY (SELECT a.*, t.* EXCLUDE(wallet), d.* EXCLUDE(wallet), m.multi, r.quiet6,
                        r.quiet_h0, k.* EXCLUDE(wallet)
      FROM a_all a LEFT JOIN a_tk t USING(wallet) LEFT JOIN a_day d USING(wallet)
      LEFT JOIN a_multi m USING(wallet) LEFT JOIN a_rest r USING(wallet) LEFT JOIN a_mk k USING(wallet))
      TO '{sql_path(out)}' (FORMAT PARQUET)""")
    res = c.sql(f"""SELECT count(*), sum((n_tk>=50)::INT), sum((n_tk>=50 AND tk_days>=10)::INT)
                    FROM '{sql_path(out)}'""").fetchall()
    _close(c, out)
    print(res)
    return res[0]


def anchors(trades, out, memory_limit="3GB", threads=3) -> tuple:
    """Behaviour that cannot be produced by hand, on the account's own orders.

      sec3     seconds in which the account sent orders in three or more markets (sec2: two or more;
               sec_max: most markets in one second)
      run_h    longest run of consecutive clock hours each holding at least one own order
      day_max  most own orders in one day (UTC)
      min_max  most own orders in one minute

    Accounts without an own order are absent from the table."""
    c = _connect(out, memory_limit, threads)
    c.execute(f"CREATE OR REPLACE TABLE te AS SELECT DISTINCT wallet, cid, ts FROM '{sql_path(trades)}' "
              "WHERE rl='T'")
    c.execute(f"""COPY (
    WITH s AS (SELECT wallet, ts, count(*) k FROM te GROUP BY 1,2),
     a1 AS (SELECT wallet, count(*) FILTER (WHERE k>=3) sec3, count(*) FILTER (WHERE k>=2) sec2,
                   max(k) sec_max FROM s GROUP BY 1),
     h AS (SELECT DISTINCT wallet, ts//3600 hr FROM te),
     hr AS (SELECT wallet, hr - row_number() OVER (PARTITION BY wallet ORDER BY hr) grp FROM h),
     a2 AS (SELECT wallet, max(n) run_h
            FROM (SELECT wallet, grp, count(*) n FROM hr GROUP BY 1,2) GROUP BY 1),
     a3 AS (SELECT wallet, max(n) day_max
            FROM (SELECT wallet, ts//86400 d, count(*) n FROM te GROUP BY 1,2) GROUP BY 1),
     a4 AS (SELECT wallet, max(n) min_max
            FROM (SELECT wallet, ts//60 m, count(*) n FROM te GROUP BY 1,2) GROUP BY 1)
    SELECT a1.*, a2.run_h, a3.day_max, a4.min_max
    FROM a1 JOIN a2 USING(wallet) JOIN a3 USING(wallet) JOIN a4 USING(wallet))
    TO '{sql_path(out)}' (FORMAT PARQUET)""")
    res = c.sql(f"""SELECT count(*), sum((sec3>=20)::INT), sum((run_h>=48)::INT),
                           sum((day_max>=3000)::INT), sum((min_max>=30)::INT)
                    FROM '{sql_path(out)}'""").fetchone()
    _close(c, out)
    print(res)
    return res
