"""Who is on the other side of the trades, and who gains from whom.

The tests of `panel`, `events`, `rounds` and `cost` follow one account at a time. Every fill has two
parties, and what one gains on it the other loses: a fill of `sh` shares at a price `pe` of the first
outcome, marked at a later price `P` of that outcome, is worth `sh * (P - pe)` to the party whose exposure
rose and the opposite to the other. Marked at the payoff, the fills of an account add up to all it won or
lost in resolved markets before fees, whatever it did with the shares afterwards, and each of those
dollars is matched to the account on the other side of the fill. Nothing else is needed to say which
class of accounts gains from which.

The stored tables do not keep the two parties of a fill together, so the fills are read again from the two
records, with exactly the rows the trade tables were built from (`records.OK_V1`, `records.v2_fills_sql`).
`extract_v1` and `extract_v2` write, under `<record>/cp`:

  pairs.parquet      one row per (mid, d, tp, mp): the fills of a market on a day between an account of
                     party `tp` that sent the order and an account of party `mp` whose order rested;
                     n (fills), sh (shares), usd, net and paid (see below)
  ledger.parquet     one row per (wid, mid, d, resting, sgn, other): the fills of a hand-operated account, by
                     whose order rested (0 it sent the order, 1 its own order rested), the direction of the change in its
                     exposure to the first outcome and the party of the other account; n, sh, usd, spe
  decisions.parquet  one row per (wid, mid, d, sgn, other): the fills of the own orders of an account on a
                     day on which the decision panel records a sale or an addition by own order; n, sh,
                     usd, spe
  volume.parquet     one row per (wid, resting): fills, shares and dollars of every account
  fees.parquet       second record only, one row per (mid, d, tp): orders, dollars and fee of the orders sent
  fees_own.parquet   second record only, one row per (wid, mid, d): the same for hand-operated accounts

`check` reconciles these tables with the account tables of the record, fill for fill, and writes
`checked.json` when they agree; `pipeline` plans the tests only for tables that have been checked.

`net` is the sum of sgn * sh and `paid` the sum of sgn * sh * pe from the side of the account that sent
the order, so that its gain at a mark P is `P * net - paid`; `spe` is the sum of sh * pe. A party is the
class of the account (the codes of `CLASS_NAMES`), with the automated accounts whose automation is
certain (`classify.certain_list`) as party 4.

`tests` marks the fills at the last price of their day, at the price seven days later and at the payoff,
and reports the gain of each party against each other one, the same for the hand-operated accounts grouped
by their own measure of selling gains before losses and by the size of their bets, and who takes the other
side of the sales and additions of the decision panel. For the first record the first two tables are also
given apart for the markets that charged a fee and for those that did not.

Limits. Gains are before fees (the second record reports the fees of the orders sent next to them). In
the markets of the first record that charge a fee the buyer receives fewer shares than the archive
stores. The dollars of a fill are those of its row in the record; where two buyers or two sellers of
opposite outcomes are matched, the two parties pay different amounts and the row holds one of them (in the
second record that of the resting order). A gain at the payoff is defined only in markets with a known
winner. Standard errors are clustered by market for the classes; for groups of accounts the largest of
the errors clustered by market, by account and by both is reported. The results of markets that settle on
the same event are not independent, and the class of an account is assigned from its whole record. The
gains among the accounts of one group cancel: for all hand-operated accounts together the row against
hand-operated accounts is zero by construction, and a sum below `ZERO_SHARE` of the dollars traded is
reported as zero, because what rounding leaves of such a sum changes from run to run.
"""
from __future__ import annotations

import gc
import json
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd

from . import CLASS_NAMES, DAY, PAYOFF1_SQL, connect, sql_path
from . import records as _rec
from .estimators import mean_se, wls

CERTAIN = 4                                    # party of an automated account with certain automation
PARTIES = (*CLASS_NAMES, "automated, certain")
# parties as the tests print them: every automated account is one party
SIDES = ("human", "automated", "occasional", "unclassified")
SIDE_OF = np.array([0, 1, 2, 3, 1])            # party code -> index in SIDES
HORIZON = 7                                    # days ahead of the short-horizon mark
TOP_MARKETS = 10                               # markets left out in the check against a few large markets
MIN_CELLS = 200                                # fewest (account, market) cells for which a rate is reported
PRICE_TOL = 1e-4                               # two mean prices of a day this close are the same trades
ZERO_SHARE = 1e-12                             # a gain below this share of the dollars traded is rounding
CHECKED = "checked.json"                       # written by `check` when the tables reconcile
PIECES = ("pairs", "ledger", "decisions", "volume")
PIECES_V2 = (*PIECES, "fees", "fees_own")
KEYS = {"pairs": ("mid", "d", "tp", "mp"), "ledger": ("wid", "mid", "d", "resting", "sgn", "other"),
        "decisions": ("wid", "mid", "d", "sgn", "other"), "volume": ("wid", "resting"),
        "fees": ("mid", "d", "tp"), "fees_own": ("wid", "mid", "d")}
SUMS = {"pairs": ("n", "sh", "usd", "net", "paid"), "ledger": ("n", "sh", "usd", "spe"),
        "decisions": ("n", "sh", "usd", "spe"), "volume": ("n", "sh", "usd"),
        "fees": ("n", "usd", "fee"), "fees_own": ("n", "usd", "fee")}


# ------------------------------------------------------------------------------------------- extraction
def _setup(con, record_dir) -> dict:
    """The small tables every chunk is joined to: parties (wallet, wid, party), mkid (cid, mid) and watch
    (wid, mid, d), the account-day-markets of the decision panel with a sale or an addition by own order."""
    g = sql_path(record_dir)
    sure = Path(record_dir) / "sure_wid.parquet"
    certain = (f"WHEN a.cls='automated' AND a.wid IN (SELECT wid FROM '{sql_path(sure)}') THEN {CERTAIN}"
               if sure.exists() else "")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE parties AS
      SELECT a.wallet, a.wid::INT wid, (CASE {certain} WHEN a.cls='human' THEN 0 WHEN a.cls='automated' THEN 1
                                         WHEN a.cls='occasional' THEN 2 ELSE 3 END)::TINYINT party
      FROM read_parquet('{g}/c*/acct.parquet') a""")
    con.execute(f"CREATE OR REPLACE TEMP TABLE mkid AS SELECT cid, mid::INT mid FROM '{g}/mkid.parquet'")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE watch AS
      SELECT DISTINCT p.wid::INT wid, i.mid, p.d::INT d FROM read_parquet('{g}/c*/panel.parquet') p
      JOIN mkid i USING(cid) WHERE p.sold_tk=1 OR p.add_tk=1""")
    n = {t: con.sql(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("parties", "mkid", "watch")}
    dup = con.sql("SELECT count(*) - count(DISTINCT wallet) FROM parties").fetchone()[0]
    if dup:
        raise RuntimeError(f"{dup} addresses occur twice in the account tables of {record_dir}")
    print(f"accounts {n['parties']:,}; markets {n['mkid']:,}; account-day-markets of the decision panel "
          f"with a sale or an addition by own order {n['watch']:,}", flush=True)
    return n


def _pieces(con, fills_sql, out: Path, name: str) -> int:
    """Write the four tables of one chunk of fills. `fills_sql` gives one row per fill: tk and mk (the
    addresses of the account that sent the order and of the one whose order rested), cid, ts, sgn (the
    direction of the change in the exposure of `tk` to the first outcome), sh, pe, usd. Returns the number
    of fills; raises when a fill names an account or a market that the stored tables do not hold."""
    con.execute(f"CREATE OR REPLACE TEMP TABLE f AS {fills_sql}")
    n_raw = con.sql("SELECT count(*) FROM f").fetchone()[0]
    con.execute(f"""CREATE OR REPLACE TEMP TABLE x AS
      SELECT i.mid, (f.ts // {DAY})::INT d, f.sgn::TINYINT sgn, f.sh, f.pe, f.usd,
             t.wid tw, t.party tp, m.wid mw, m.party mp
      FROM f JOIN mkid i ON i.cid = f.cid JOIN parties t ON t.wallet = f.tk
             JOIN parties m ON m.wallet = f.mk""")
    n = con.sql("SELECT count(*) FROM x").fetchone()[0]
    if n != n_raw:
        raise RuntimeError(f"{name}: {n_raw:,} usable fills, of which {n:,} between accounts and in markets "
                           "of the stored tables: the record on disk is not the one the tables were built from")
    if not n:
        return 0
    q = {
        "pairs": """SELECT mid, d, tp, mp, count(*)::BIGINT n, sum(sh) sh, sum(usd) usd, sum(sgn*sh) net,
                           sum(sgn*sh*pe) paid FROM x GROUP BY 1,2,3,4""",
        "ledger": """SELECT tw wid, mid, d, 0::TINYINT resting, sgn, mp other, count(*)::BIGINT n, sum(sh) sh,
                            sum(usd) usd, sum(sh*pe) spe FROM x WHERE tp=0 GROUP BY 1,2,3,5,6
                     UNION ALL
                     SELECT mw, mid, d, 1::TINYINT, (-sgn)::TINYINT, tp, count(*)::BIGINT, sum(sh), sum(usd),
                            sum(sh*pe) FROM x WHERE mp=0 GROUP BY 1,2,3,5,6""",
        "decisions": """SELECT x.tw wid, x.mid, x.d, x.sgn, x.mp other, count(*)::BIGINT n, sum(x.sh) sh,
                               sum(x.usd) usd, sum(x.sh*x.pe) spe
                        FROM x JOIN watch w ON w.wid=x.tw AND w.mid=x.mid AND w.d=x.d GROUP BY 1,2,3,4,5""",
        "volume": """SELECT tw wid, 0::TINYINT resting, count(*)::BIGINT n, sum(sh) sh, sum(usd) usd
                     FROM x GROUP BY 1
                     UNION ALL SELECT mw, 1::TINYINT, count(*)::BIGINT, sum(sh), sum(usd) FROM x GROUP BY 1"""}
    for k, sql in q.items():
        _copy(con, sql, out / "_pieces" / k / f"{name}.parquet")
    return n


def _copy(con, sql, path: Path) -> None:
    """Write a query to `path` through a scratch name, so that a file cut short is never read as a piece."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    con.execute(f"COPY ({sql}) TO '{sql_path(tmp)}' (FORMAT PARQUET)")
    os.replace(tmp, path)


def _marker(mark: Path, ident: list[str], what: str) -> int | None:
    """Fills of a finished chunk; None when it is still to do. Raises when the chunk is not the one the
    marker describes."""
    got = _rec._read_marker(mark)
    if got is None:
        return None
    if got[2:] != ident:
        raise RuntimeError(f"{what} was extracted from {' '.join(got[2:])} and is now {' '.join(ident)}: "
                           f"the record changed, remove {mark.parent.parent} and extract again")
    return int(got[0])


def extract_v1(archive_dir, record_dir, out_dir=None, memory_limit="6GB", threads=8) -> dict:
    """Read the first record once and write the tables of this module under `out_dir` (default
    `<record_dir>/cp`). A finished chunk leaves a marker, so an interrupted run resumes at the first
    unfinished chunk; the pieces are joined by `consolidate` when every chunk is done, and removed with
    the markers once the tables are written."""
    out = Path(out_dir) if out_dir else Path(record_dir) / "cp"
    (out / "_done").mkdir(parents=True, exist_ok=True)
    (out / CHECKED).unlink(missing_ok=True)
    files = _rec._archive_files(archive_dir)
    chunks = _rec.v1_chunks(files)
    con = _rec._connect(":memory:", out / "_spill", memory_limit, threads)
    _setup(con, record_dir)
    t, tot = time.time(), 0
    print(f"{len(files)} daily files in {len(chunks)} chunks", flush=True)
    for i, ch in enumerate(chunks):
        mark = out / "_done" / f"{i:04d}"
        ident = [os.path.basename(ch[0]), os.path.basename(ch[-1]), str(len(ch))]
        done = _marker(mark, ident, f"chunk {i}")
        if done is not None:
            tot += done
            continue
        n = _pieces(con, f"""SELECT lower(taker) tk, lower(maker) mk, condition_id cid, block_timestamp ts,
                                    D::INT sgn, usdc_amount/price sh, p_event pe, usdc_amount usd
                             FROM {_rec._file_list(ch)} WHERE {_rec.OK_V1}""", out, f"c{i:04d}")
        mark.write_text(f"{n} 0 {' '.join(ident)}")
        tot += n
        print(f"chunk {i+1}/{len(chunks)} {ident[0][:10]}..{ident[1][:10]} fills {n:,} | total {tot:,} | "
              f"{round(time.time()-t)} s", flush=True)
    con.close()
    _rec._cleanup(out / "_spill")
    return {"fills": int(tot), "chunks": len(chunks), **consolidate(out, PIECES, tot)}


def extract_v2(tape_dir, conditions, record_dir, out_dir=None, exclude_mk=None, w0=None, w1=None,
               memory_limit="6GB", threads=8, window=_rec.V2_WINDOW) -> dict:
    """The same for the second record, window by window of the tape (`records.v2_trades`), with the fees
    of the orders sent. `exclude_mk`: the market table of the first record, as when the record was built.
    The pieces are joined only when every window of the tape is done."""
    out = Path(out_dir) if out_dir else Path(record_dir) / "cp"
    (out / "_done").mkdir(parents=True, exist_ok=True)
    (out / CHECKED).unlink(missing_ok=True)
    rng, lo0, hi1, nw = _rec.v2_windows(tape_dir, window)
    w0 = 0 if w0 is None else max(0, w0)
    w1 = nw - 1 if w1 is None else min(w1, nw - 1)
    con = _rec._connect(":memory:", out / f"_spill_{w0}", memory_limit, threads)
    _setup(con, record_dir)
    con.execute(f"CREATE OR REPLACE TEMP TABLE tok AS {_rec.v2_tokens_sql(conditions, exclude_mk)}")
    exch = ",".join(f"'{e}'" for e in _rec.V2_EXCHANGES)
    t, tot = time.time(), 0
    print(f"{len(rng)} chunk files, blocks {lo0}-{hi1}, {nw} windows of {window} blocks", flush=True)
    for i in range(w0, w1 + 1):
        mark = out / "_done" / f"{i:04d}"
        lo, hi = lo0 + i * window, lo0 + (i + 1) * window
        ident = [str(lo), str(min(hi, hi1 + 1))]
        done = _marker(mark, ident, f"window {i}")
        if done is not None:
            tot += done
            continue
        files = [p for a, b, p in rng if b >= lo and a < hi]
        n = 0
        if files:
            src = _rec._file_list(files)
            n = _pieces(con, f"""SELECT taker tk, maker mk, cid, ts, (-ms)::INT sgn, sh, pe, usdc usd
                                 FROM ({_rec.v2_fills_sql(src, lo, hi)})""", out, f"w{i:04d}")
            # the summary row of every order sent: its `maker` field is the account that sent it
            con.execute(f"""CREATE OR REPLACE TEMP TABLE o AS
              SELECT i.mid, (r.ts // {DAY})::INT d, p.wid, p.party tp, r.usd, r.fee
              FROM (SELECT DISTINCT ON (tx_hash, evt_index) lower(maker) wallet, token_id, usdc usd,
                           fee_raw / 1e6 fee, epoch(ts_utc)::BIGINT ts
                    FROM {src} WHERE exchange IN ({exch}) AND event='OrderFilled' AND is_taker_order
                      AND shares > 0 AND block_number >= {lo} AND block_number < {hi}) r
              JOIN tok k USING(token_id) JOIN mkid i ON i.cid = k.cid JOIN parties p USING(wallet)""")
            _copy(con, "SELECT mid, d, tp, count(*)::BIGINT n, sum(usd) usd, sum(fee) fee FROM o "
                       "GROUP BY 1,2,3", out / "_pieces" / "fees" / f"w{i:04d}.parquet")
            _copy(con, "SELECT wid, mid, d, count(*)::BIGINT n, sum(usd) usd, sum(fee) fee FROM o "
                       "WHERE tp=0 GROUP BY 1,2,3", out / "_pieces" / "fees_own" / f"w{i:04d}.parquet")
        mark.write_text(f"{n} {len(files)} {' '.join(ident)}")
        tot += n
        print(f"window {i+1}/{nw} blocks {lo}-{hi} files {len(files)} fills {n:,} | total {tot:,} | "
              f"{round(time.time()-t)} s", flush=True)
    con.close()
    _rec._cleanup(out / f"_spill_{w0}")
    done = [_rec._read_marker(out / "_done" / f"{i:04d}") for i in range(nw)]
    if any(m is None for m in done):
        return {"fills": int(tot), "windows": nw, "windows_done": sum(m is not None for m in done)}
    return {"fills": sum(int(m[0]) for m in done), "windows": nw, "windows_done": nw,
            **consolidate(out, PIECES_V2, sum(int(m[0]) for m in done))}


def consolidate(out_dir, names=PIECES, fills=None, memory_limit="4GB", threads=4) -> dict:
    """Join the pieces of every table by adding up the rows of the same key (a day of the second record
    lies in two windows), and check that every table holds each fill once: `fills` in `pairs`, twice
    that in `volume`."""
    out = Path(out_dir)
    con = connect(memory_limit=memory_limit, threads=threads, keep_order=False,
                  temp_directory=out / "_spill_c", max_temp_gb=20)
    res = {}
    for k in names:
        if not list((out / "_pieces" / k).glob("*.parquet")):
            raise FileNotFoundError(f"no pieces of the table {k} under {out}/_pieces")
        src = f"read_parquet('{sql_path(out / '_pieces' / k)}/*.parquet')"
        keys = ", ".join(KEYS[k])
        sums = ", ".join(f"sum({c}){'::BIGINT' if c == 'n' else ''} {c}" for c in SUMS[k])
        _copy(con, f"SELECT {keys}, {sums} FROM {src} GROUP BY {keys} ORDER BY {keys}", out / f"{k}.parquet")
        res[k] = con.sql(f"SELECT count(*), sum(n) FROM '{sql_path(out / (k + '.parquet'))}'").fetchone()
        print(f"{k}: rows {res[k][0]:,}; fills or orders {res[k][1]:,}", flush=True)
    con.close()
    _rec._cleanup(out / "_spill_c")
    if fills is not None and (res["pairs"][1] != fills or res["volume"][1] != 2 * fills):
        raise RuntimeError(f"{fills:,} fills were read, the pair table holds {res['pairs'][1]:,} and the "
                           f"volume table {res['volume'][1]:,} fill sides")
    # the tables are complete: the pieces and the markers of the chunks are no longer needed
    _rec._cleanup(out / "_pieces", out / "_done")
    return {k: int(v[0]) for k, v in res.items()}


def check(record_dir, out_dir=None) -> dict:
    """Reconcile the extracted tables with the stored ones; raises on any difference, and writes the
    counts to `checked.json` next to the tables when they agree (the tests are planned only then).

    Every account must have as many fills in `volume` as its row of the account table (`fills`), no
    account may be missing from the account tables, the ledger must hold the fills of the hand-operated
    accounts exactly, the two sides of the pair table must add up to the fills of each class, and the
    decision rows of a hand-operated account must be rows of its ledger."""
    g = sql_path(record_dir)
    out = Path(out_dir) if out_dir else Path(record_dir) / "cp"
    (out / CHECKED).unlink(missing_ok=True)
    o = sql_path(out)
    con = connect(memory_limit="3GB", threads=4)
    acct = f"read_parquet('{g}/c*/acct.parquet')"
    bad, n_acct, n_vol = con.sql(f"""
      SELECT count(*) FILTER (WHERE coalesce(v.n, 0) <> a.fills), count(*), count(v.wid)
      FROM {acct} a LEFT JOIN (SELECT wid, sum(n) n FROM '{o}/volume.parquet' GROUP BY 1) v USING(wid)
      """).fetchone()
    extra = con.sql(f"SELECT count(*) FROM (SELECT DISTINCT wid FROM '{o}/volume.parquet') v "
                    f"ANTI JOIN {acct} a USING(wid)").fetchone()[0]
    led, own = con.sql(f"""
      SELECT (SELECT sum(n) FROM '{o}/ledger.parquet'),
             (SELECT sum(a.fills) FROM {acct} a WHERE a.cls='human')""").fetchone()
    pairs, vol = con.sql(f"SELECT (SELECT sum(n) FROM '{o}/pairs.parquet'), "
                         f"(SELECT sum(n) FROM '{o}/volume.parquet')").fetchone()
    by_party = con.sql(f"""
      WITH p AS (SELECT tp party, sum(n) n FROM '{o}/pairs.parquet' GROUP BY 1
                 UNION ALL SELECT mp, sum(n) FROM '{o}/pairs.parquet' GROUP BY 1),
           a AS (SELECT (CASE cls WHEN 'human' THEN 0 WHEN 'automated' THEN 1 WHEN 'occasional' THEN 2
                         ELSE 3 END) side, sum(fills) n FROM {acct} GROUP BY 1)
      SELECT a.side, a.n, (SELECT sum(n) FROM p WHERE (CASE WHEN party={CERTAIN} THEN 1 ELSE party END)
                                                      = a.side) FROM a ORDER BY 1""").fetchall()
    # the decisions of a hand-operated account are rows of its ledger
    dec = con.sql(f"""
      SELECT count(*), count(*) FILTER (WHERE l.n IS NULL OR l.n <> x.n OR abs(l.sh - x.sh) > 1e-6 * x.sh)
      FROM '{o}/decisions.parquet' x
      JOIN (SELECT wid FROM {acct} WHERE cls='human') h USING(wid)
      LEFT JOIN (SELECT * FROM '{o}/ledger.parquet' WHERE resting=0) l
        ON l.wid=x.wid AND l.mid=x.mid AND l.d=x.d AND l.sgn=x.sgn AND l.other=x.other""").fetchone()
    con.close()
    res = {"accounts": int(n_acct), "accounts_with_fills": int(n_vol),
           "accounts_with_another_number_of_fills": int(bad), "accounts_not_in_the_account_tables": int(extra),
           "fills": int(pairs), "fill_sides": int(vol), "ledger_fill_sides": int(led),
           "hand_operated_fill_sides": int(own),
           "fill_sides_by_class": {CLASS_NAMES[int(s)]: [int(a), int(p)] for s, a, p in by_party},
           "decision_rows_of_hand_operated_accounts": int(dec[0]), "of_which_not_in_the_ledger": int(dec[1])}
    print(json.dumps(res, indent=1))
    wrong = (bad or extra or vol != 2 * pairs or led != own or dec[1]
             or any(a != p for _, a, p in by_party))
    if wrong:
        raise RuntimeError("the extracted tables do not reconcile with the stored tables (see above)")
    (out / CHECKED).write_text(json.dumps(res, indent=1))
    return res


# ------------------------------------------------------------------------------------------------- tests
def _marks(con, record_dir, out, px=None, mkid=None, only=None) -> None:
    """Temp table `marks`: for every market-day of the pair table the last price of the first outcome that
    day (p_close), its value `HORIZON` days later (v7: the last price by then, or the payoff when the
    market's last trade is earlier and its winner is known) and the payoff (pay, missing without a winner).
    `px` and `mkid`: the price table and the market ids, by default those of the record. `only`: a
    condition on the market id; the tables that are joined to the marks then cover those markets alone."""
    g, o = sql_path(record_dir), sql_path(out)
    px = sql_path(px) if px else f"{g}/px.parquet"
    mkid = sql_path(mkid) if mkid else f"{g}/mkid.parquet"
    days = f"(SELECT DISTINCT mid, d FROM '{o}/pairs.parquet'{' WHERE ' + only if only else ''})"
    con.execute(f"CREATE OR REPLACE TEMP TABLE pxm AS SELECT i.mid::INT mid, x.d::INT d, x.p "
                f"FROM '{px}' x JOIN '{mkid}' i USING(cid)")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE marks AS
      WITH k AS (SELECT mid, d, d + {HORIZON} d7 FROM {days}),
           m AS (SELECT i.mid::INT mid, ({PAYOFF1_SQL})::DOUBLE pay, (t_last // {DAY})::INT d_end
                 FROM '{g}/mk.parquet' JOIN '{mkid}' i USING(cid))
      SELECT k.mid, k.d, c.p p_close, m.pay, m.d_end,
             CASE WHEN m.pay IS NOT NULL AND k.d7 > m.d_end THEN m.pay ELSE a.p END v7
      FROM k JOIN pxm c ON c.mid = k.mid AND c.d = k.d JOIN m ON m.mid = k.mid
           ASOF LEFT JOIN pxm a ON k.mid = a.mid AND k.d7 >= a.d""")
    n, nk, bad = con.sql(f"SELECT count(*), (SELECT count(*) FROM {days}), "
                         f"count(*) FILTER (WHERE v7 IS NULL) FROM marks").fetchone()
    if n != nk or bad:
        raise RuntimeError(f"{nk:,} market-days with fills, {n:,} with a last price, {bad:,} without a "
                           "later price: the price table is not that of the record")


def _largest(*errors) -> float:
    """The largest of the standard errors that could be computed."""
    v = [float(e) for e in errors if e is not None and np.isfinite(e)]
    return max(v) if v else float("nan")


def _wmean(y, w, cl, cl2=None) -> tuple:
    """Weighted mean of `y`, its standard error and the number of rows.

    With two groupings the error is the largest of three: clustered by `cl`, by `cl2`, and by both. The
    two-way variance is the sum of the two one-way variances minus that of their pairs. It is not bound to
    be positive, and where a few large cells carry the sum it falls far below either one-way variance
    (among accounts that trade with each other the gains cancel inside a market)."""
    b, se, n = mean_se(y, cl=cl, cl2=cl2, w=w)
    if cl2 is not None and n:
        se = _largest(se, *[mean_se(y, cl=c, w=w)[1] for c in (cl, cl2)])
    return b, se, n


def _rate(g, usd, cl, cl2=None) -> dict | None:
    """Dollars gained per dollar traded (the sum of `g` over the sum of `usd`) with its standard error,
    clustered by `cl` (and `cl2`); rows with a missing gain are left out."""
    ok = np.isfinite(g) & (usd > 0)
    if ok.sum() < 2:
        return None
    b, se, n = _wmean(g[ok] / usd[ok], usd[ok], cl[ok], None if cl2 is None else cl2[ok])
    tot, gain = float(usd[ok].sum()), float(g[ok].sum())
    if abs(gain) < ZERO_SHARE * tot:
        # The gains among the accounts of one group cancel; what the sum leaves is rounding, of a size and
        # sign that change from run to run.
        b = gain = 0.0
    return {"b": b, "se": se, "n": n, "usd": tot, "gain": gain}


def _pct(o) -> str:
    return _ci(o["b"], o["se"]) if o else "n/a"


def _ci(b, se, scale=100.0, digits=2) -> str:
    if b is None or not np.isfinite(b):
        return "n/a"
    b, s = b * scale, (se if np.isfinite(se) else float("nan")) * scale
    return f"{b:+.{digits}f} [{b - 1.96 * s:+.{digits}f}, {b + 1.96 * s:+.{digits}f}]"


SIDE_SQL = f"(CASE WHEN {{0}}={CERTAIN} THEN 1 ELSE {{0}} END)::TINYINT"
MARKS = (("close", "at the close of the day"), ("d7", f"{HORIZON} days later"), ("res", "at the payoff"))


def class_table(con, out) -> dict:
    """The gain of each class against each other one, from the pair table marked by `_marks`.

    For an ordered pair (a sends the orders, b rests) the gain is that of a. For two classes regardless of
    who sent the order, the gain of a against b is what a gains on its orders filled by b minus what b
    gains on its orders filled by a, per dollar traded between them; standard errors are clustered by
    market, and by the last trading day of the market as a check on markets that settle together."""
    M = con.sql(f"""
      SELECT p.mid, {SIDE_SQL.format('p.tp')} a, {SIDE_SQL.format('p.mp')} b, sum(p.n) n, sum(p.usd) usd,
             sum(m.p_close * p.net - p.paid) g_close, sum(m.v7 * p.net - p.paid) g_d7,
             sum(m.pay * p.net - p.paid) g_res, any_value(m.d_end) d_end
      FROM '{sql_path(out)}/pairs.parquet' p JOIN marks m USING(mid, d) GROUP BY 1,2,3""").df()
    tot_usd, tot_n = float(M.usd.sum()), int(M.n.sum())
    res_usd = float(M.usd[M.g_res.notna()].sum())
    res = {"fills": tot_n, "usd": tot_usd, "usd_in_markets_with_a_winner": res_usd, "ordered": {}, "net": {},
           "class_total": {}}
    print(f"fills {tot_n:,}; dollars traded {tot_usd:,.0f}, of which in markets with a known winner "
          f"{100 * res_usd / tot_usd:.1f}%")
    print("== who trades with whom: share of the dollars traded, the sender of the order in the rows ==")
    sh = M.groupby(["a", "b"]).usd.sum().unstack(fill_value=0.0) / tot_usd
    res["share_of_dollars"] = {SIDES[a]: {SIDES[b]: float(sh.loc[a, b]) for b in sh.columns} for a in sh.index}
    print("   " + " " * 14 + "".join(f"{s:>14s}" for s in SIDES) + f"{'all':>14s}")
    for a in sh.index:
        print(f"   {SIDES[a]:14s}" + "".join(f"{100 * sh.loc[a, b]:13.2f}%" for b in sh.columns)
              + f"{100 * sh.loc[a].sum():13.2f}%")
    print("== gain of the account that sent the order, cents per dollar traded ==")
    for a in range(len(SIDES)):
        for b in range(len(SIDES)):
            d = M[(M.a == a) & (M.b == b)]
            if len(d) < MIN_CELLS:
                continue
            o = {k: _rate(d[f"g_{k}"].to_numpy(float), d.usd.to_numpy(float), d.mid.to_numpy())
                 for k, _ in MARKS}
            o["usd"] = float(d.usd.sum())
            res["ordered"][f"{SIDES[a]}|{SIDES[b]}"] = o
            print(f"   {SIDES[a]:13s} filled by {SIDES[b]:13s} dollars {o['usd']:>16,.0f} | "
                  + " | ".join(f"{lab} {_pct(o[k])}" for k, lab in MARKS))
    # two classes regardless of who sent the order: one signed row per market and ordered pair
    S = pd.concat([M.assign(x=M.a, y=M.b, s=1.0), M.assign(x=M.b, y=M.a, s=-1.0)], ignore_index=True)
    S = S[S.x != S.y]
    for k, _ in MARKS:
        S[f"g_{k}"] = S[f"g_{k}"] * S.s
    N = S.groupby(["x", "y", "mid"], as_index=False).agg(
        usd=("usd", "sum"), g_close=("g_close", lambda v: v.sum(min_count=len(v))),
        g_d7=("g_d7", lambda v: v.sum(min_count=len(v))), g_res=("g_res", lambda v: v.sum(min_count=len(v))),
        d_end=("d_end", "first"))
    print("== gain of the class in the rows against the class named, whoever sent the order: cents per "
          "dollar traded between them [clustered by market]; (clustered by last trading day); dollars ==")
    for a in range(len(SIDES)):
        for b in range(len(SIDES)):
            d = N[(N.x == a) & (N.y == b)]
            if a == b or len(d) < MIN_CELLS:
                continue
            o = {}
            for k, _ in MARKS:
                g, u = d[f"g_{k}"].to_numpy(float), d.usd.to_numpy(float)
                r = _rate(g, u, d.mid.to_numpy())
                if r:
                    r["se_by_last_day"] = _rate(g, u, d.d_end.to_numpy())["se"]
                    top = np.argsort(-u)[:TOP_MARKETS]
                    keep = np.ones(len(u), bool)
                    keep[top] = False
                    r["without_the_largest_markets"] = _rate(g[keep], u[keep], d.mid.to_numpy()[keep])
                o[k] = r
            res["net"][f"{SIDES[a]}|{SIDES[b]}"] = o
            if a < b:
                r = o["res"]
                print(f"   {SIDES[a]:13s} against {SIDES[b]:13s} "
                      + " | ".join(f"{lab} {_pct(o[k])}" for k, lab in MARKS)
                      + (f" (± {196 * r['se_by_last_day']:.2f}) | {r['gain']:+,.0f} dollars on "
                         f"{r['usd']:,.0f} | without the {TOP_MARKETS} largest markets "
                         f"{_pct(r['without_the_largest_markets'])}" if r else ""))
    T = N.groupby(["x", "mid"], as_index=False).agg(
        usd=("usd", "sum"), g_close=("g_close", lambda v: v.sum(min_count=len(v))),
        g_d7=("g_d7", lambda v: v.sum(min_count=len(v))), g_res=("g_res", lambda v: v.sum(min_count=len(v))),
        d_end=("d_end", "first"))
    print("== gain of each class against all the others ==")
    for a in range(len(SIDES)):
        d = T[T.x == a]
        if len(d) < MIN_CELLS:
            continue
        o = {k: _rate(d[f"g_{k}"].to_numpy(float), d.usd.to_numpy(float), d.mid.to_numpy()) for k, _ in MARKS}
        if o["res"]:
            o["res"]["se_by_last_day"] = _rate(d.g_res.to_numpy(float), d.usd.to_numpy(float),
                                               d.d_end.to_numpy())["se"]
        res["class_total"][SIDES[a]] = o
        r = o["res"]
        print(f"   {SIDES[a]:13s} " + " | ".join(f"{lab} {_pct(o[k])}" for k, lab in MARKS)
              + (f" (± {196 * r['se_by_last_day']:.2f}) | {r['gain']:+,.0f} dollars on {r['usd']:,.0f}"
                 if r else ""))
    return res


def _cells(con, out) -> dict:
    """The ledger by (account, market, whose order rested, party of the other account), with the gain of
    the hand-operated account at the three marks. Checked against the pair table: what the hand-operated
    accounts gain on the orders they sent is the gain of the pair table's senders of that class."""
    o = sql_path(out)
    C = con.sql(f"""
      SELECT l.wid, l.mid, l.resting, l.other, sum(l.n) n, sum(l.usd) usd,
             sum(l.sgn * (m.p_close * l.sh - l.spe)) g_close, sum(l.sgn * (m.v7 * l.sh - l.spe)) g_d7,
             sum(l.sgn * (m.pay * l.sh - l.spe)) g_res
      FROM '{o}/ledger.parquet' l JOIN marks m USING(mid, d) GROUP BY 1,2,3,4""").fetchnumpy()
    C = {k: (v.filled(np.nan) if isinstance(v, np.ma.MaskedArray) else v) for k, v in C.items()}
    for k in ("usd", "g_close", "g_d7", "g_res"):
        C[k] = C[k].astype(np.float64)
    ref = con.sql(f"""
      SELECT sum(CASE WHEN p.tp=0 THEN m.v7 * p.net - p.paid END),
             -sum(CASE WHEN p.mp=0 THEN m.v7 * p.net - p.paid END),
             sum(CASE WHEN p.tp=0 THEN p.usd END), sum(CASE WHEN p.mp=0 THEN p.usd END)
      FROM '{o}/pairs.parquet' p JOIN marks m USING(mid, d)""").fetchone()
    own, rest = C["resting"] == 0, C["resting"] == 1
    got = (C["g_d7"][own].sum(), C["g_d7"][rest].sum(), C["usd"][own].sum(), C["usd"][rest].sum())
    scale = max(abs(float(ref[2])), 1.0)
    if any(abs(float(a) - float(b)) > 1e-6 * scale for a, b in zip(got, ref, strict=True)):
        raise RuntimeError(f"the ledger and the pair table disagree on the hand-operated accounts: "
                           f"{got} against {ref}")
    C["side"] = SIDE_OF[C["other"]]
    return C


def _block(C, mask, fee=None) -> dict:
    """Gain per dollar of the cells of `mask` at the three marks: against each party with both roles
    together, and against every party by role. `fee`: (dollars of fee on the orders sent, of which in
    markets with a winner)."""
    out = {}
    rows = [(f"against {s}", C["side"] == i) for i, s in enumerate(SIDES)]
    rows += [("against automated, certain", C["other"] == CERTAIN), ("against all, orders it sent", C["resting"] == 0),
             ("against all, its resting orders", C["resting"] == 1), ("against all", np.ones(len(mask), bool))]
    tot = float(C["usd"][mask].sum())
    for lab, m in rows:
        m = m & mask
        if m.sum() < MIN_CELLS:
            continue
        o = {k: _rate(C[f"g_{k}"][m], C["usd"][m], C["mid"][m], C["wid"][m]) for k, _ in MARKS}
        o["usd"] = float(C["usd"][m].sum())
        o["share_of_dollars"] = o["usd"] / tot
        out[lab] = o
        r = o["res"]
        print(f"      {lab:32s} {100 * o['share_of_dollars']:5.1f}% of its dollars | "
              + " | ".join(f"{lab_} {_pct(o[k])}" for k, lab_ in MARKS)
              + (f" | {r['gain']:+,.0f} dollars" if r else ""))
    if fee is not None and "against all, orders it sent" in out:
        o = out["against all, orders it sent"]
        out["fee"] = {"dollars": fee[0], "of_which_in_markets_with_a_winner": fee[1],
                      "share_of_the_dollars_of_its_orders": fee[0] / o["usd"]}
        r = o["res"]
        print(f"      fees on the orders it sent: {fee[0]:,.0f} dollars, {100 * fee[0] / o['usd']:.2f}% of their "
              "dollars" + (f"; at the payoff after fees {100 * (r['gain'] - fee[1]) / r['usd']:+.2f} cents per "
                           "dollar" if r else ""))
    return out


def _contrast(C, hi, lo, extra) -> dict:
    """Gain per dollar of the cells of `hi` minus that of `lo`, on the cells of `extra`, at the three
    marks; weighted by the dollars, with the largest of the errors clustered by market, by account and by
    both (`_wmean`)."""
    out = {}
    m = (hi | lo) & extra
    for k, _ in MARKS:
        g = C[f"g_{k}"][m]
        ok = np.isfinite(g)
        if ok.sum() < 2 * MIN_CELLS:
            continue
        y, x, w = (g / C["usd"][m])[ok], hi[m][ok].astype(float), C["usd"][m][ok]
        c1, c2 = C["mid"][m][ok], C["wid"][m][ok]
        r = wls(y, x, w=w, cl=c1, cl2=c2, names=["x"])
        se = _largest(r["se"]["x"], *[wls(y, x, w=w, cl=c, names=["x"])["se"]["x"] for c in (c1, c2)])
        out[k] = {"b": r["coef"]["x"], "se": se, "n": r["n"]}
    return out


def account_tables(con, out, thirds=None, sizes=None, labels=None) -> dict:
    """Whom the hand-operated accounts trade with and what they gain against each party: all of them, by
    third of the account's own measure of selling gains before losses (`thirds`: third by account id) and
    by group of the size of its bets (`sizes`: group by account id, `labels`: the names of the groups)."""
    C = _cells(con, out)
    fee = None
    if (Path(out) / "fees_own.parquet").exists():
        f = con.sql(f"""SELECT f.wid, sum(f.fee) fee,
                               coalesce(sum(f.fee) FILTER (WHERE m.pay IS NOT NULL), 0) fee_res
                        FROM '{sql_path(out)}/fees_own.parquet' f JOIN marks m USING(mid, d)
                        GROUP BY 1""").df().set_index("wid").fillna(0.0)
        fee = f

    def fees(wids):
        if fee is None:
            return None
        x = fee.reindex(wids).fillna(0.0)
        return float(x.fee.sum()), float(x.fee_res.sum())

    uw = np.unique(C["wid"])
    res = {"accounts": len(uw), "cells": len(C["wid"]), "groups": {}, "contrasts": {}}
    print(f"\n######## hand-operated accounts: {len(uw):,} accounts, {len(C['wid']):,} account-markets; "
          "cents per dollar traded [clustered by market and account]")
    every = np.ones(len(C["wid"]), bool)
    print("   all hand-operated accounts")
    res["groups"]["all"] = _block(C, every, fees(uw))
    auto = C["side"] == 1
    for name, grp, names in (("own measure", thirds, ("lowest third", "middle third", "highest third")),
                             ("size", sizes, labels)):
        if grp is None:
            continue
        g = grp.reindex(C["wid"]).to_numpy()
        masks = []
        for k, nm in enumerate(names):
            m = g == k
            masks.append(m)
            wids = grp.index[grp == k]
            print(f"   {name}, {nm}: {len(wids):,} accounts")
            res["groups"][f"{name}|{nm}"] = _block(C, m, fees(wids))
        for lab, extra in (("against automated", auto), ("against all", every)):
            r = res["contrasts"][f"{name}|{lab}"] = _contrast(C, masks[-1], masks[0], extra)
            print(f"   {name}, {names[-1]} minus {names[0]}, {lab}: "
                  + " | ".join(f"{lab_} {_ci(r[k]['b'], r[k]['se'])}" for k, lab_ in MARKS if k in r))
    del C
    gc.collect()
    return res


def decision_tables(con, out, rows: pd.DataFrame, thirds=None) -> dict:
    """Who takes the other side of the sales and the additions by own order of the decision panel, and
    what that party gains on the shares: `rows` are rows of `cost.panel_rows` with a sale or an addition
    by own order; `thirds` gives the third of the own measure of the hand-operated accounts."""
    res = {}
    rows = rows.reset_index(drop=True)
    for kind, flag, sign, px_col in (("sales", "sold_tk", -1, "stok"), ("additions", "add_tk", 1, "atok")):
        r = rows[rows[flag] == 1].reset_index(drop=True)
        if not len(r):
            continue
        con.register("k", pd.DataFrame({"i": np.arange(len(r)), "wid": r.wid.to_numpy(np.int64),
                                        "mid": r.cidc.to_numpy(np.int64), "d": r["d"].to_numpy(np.int64),
                                        "sgn": sign * r.side.to_numpy(np.int64)}))
        x = con.sql(f"""SELECT k.i, {SIDE_SQL.format('x.other')} side, sum(x.n) n, sum(x.sh) sh,
                               sum(x.spe) spe
                        FROM k JOIN '{sql_path(out)}/decisions.parquet' x
                          ON x.wid = k.wid AND x.mid = k.mid AND x.d = k.d AND x.sgn = k.sgn
                        GROUP BY 1,2""").df()
        con.unregister("k")
        long = r.side.to_numpy()[x.i.to_numpy()] > 0
        px1 = x.spe.to_numpy() / x.sh.to_numpy()
        x["price"] = np.where(long, px1, 1 - px1)             # price of the side held
        for c in ("ctok", "wtok", "r7", "gain", "wid", "cidc", "cls"):
            x[c] = r[c].to_numpy()[x.i.to_numpy()]
        # the other party's gain per share: it bought what was sold, it sold what was added
        s = -sign
        x["g_close"] = s * (x.ctok - x.price)
        x["g_d7"] = s * (x.ctok + x.r7 - x.price)
        x["g_res"] = s * (x.wtok - x.price)
        # The panel prices a sale on the shares that reduce the position. On a day on which the account
        # sold more than it held, or traded through a flat position, the fills in that direction are more
        # than the sale; only the days whose fills have the stored price of the sale are kept.
        tot = x.groupby("i").agg(sh=("sh", "sum"), spe=("spe", "sum"))
        p1 = (tot.spe / tot.sh).to_numpy()
        mine = np.where(r.side.to_numpy()[tot.index.to_numpy()] > 0, p1, 1 - p1)
        stored = r[px_col].to_numpy()[tot.index.to_numpy()]
        exact = pd.Series(np.abs(mine - stored) < PRICE_TOL, index=tot.index)
        o = res[kind] = {"rows": len(r), "rows_with_fills": len(tot), "rows_kept": int(exact.sum()),
                         "rows_kept_by_class": {c: float(exact[r.cls.to_numpy()[exact.index] == c].mean())
                                                for c in ("human", "automated")
                                                if (r.cls.to_numpy()[exact.index] == c).any()}}
        print(f"\n######## {kind} by own order: decision rows {len(r):,}, with their fills "
              f"{len(tot):,} ({100 * len(tot) / len(r):.2f}%); kept, the fills having the stored price of the "
              f"{kind[:-1]}: {int(exact.sum()):,} ("
              + ", ".join(f"{c} {100 * v:.1f}%" for c, v in o["rows_kept_by_class"].items()) + ")")
        x = x[exact.reindex(x.i).to_numpy()]
        for c in ("human", "automated"):
            for st, gv in (("in gain", 1), ("in loss", 0)):
                e = x[(x.cls == c) & (x.gain == gv)]
                if len(e) < MIN_CELLS:
                    continue
                tb = o[f"{c}|{st}"] = {}
                print(f"   {c}, positions {st}: shares {e.sh.sum():,.0f}; the other party's gain per share, "
                      "cents")
                for i, sname in enumerate(SIDES):
                    ee = e[e.side == i]
                    if len(ee) < MIN_CELLS:
                        continue
                    t = {"share_of_shares": float(ee.sh.sum() / e.sh.sum())}
                    for k, _ in MARKS:
                        b, se, n = _wmean(ee[f"g_{k}"].to_numpy(float), ee.sh.to_numpy(float),
                                          ee.cidc.to_numpy(), ee.wid.to_numpy())
                        t[k] = {"b": b, "se": se, "n": n}
                    tb[sname] = t
                    print(f"      {sname:13s} {100 * t['share_of_shares']:5.1f}% of the shares | "
                          + " | ".join(f"{lab} {_ci(t[k]['b'], t[k]['se'])}" for k, lab in MARKS))
        if thirds is not None:
            e = x[(x.cls == "human") & (x.gain == (1 if kind == "sales" else 0))].copy()
            e["third"] = thirds.reindex(e.wid).to_numpy()
            o["automated_share_by_third"] = {}
            for k, nm in enumerate(("lowest third", "middle third", "highest third")):
                ee = e[e.third == k]
                if len(ee) >= MIN_CELLS:
                    v = float(ee.sh[ee.side == 1].sum() / ee.sh.sum())
                    o["automated_share_by_third"][nm] = v
            if o["automated_share_by_third"]:
                print("   hand-operated, share of the shares taken by automated accounts, by third of the "
                      "own measure: " + ", ".join(f"{k} {100 * v:.1f}%"
                                                  for k, v in o["automated_share_by_third"].items()))
    return res


def tests(record_dir, panel_glob, acct_glob, mkid, px, ev_glob, out_json, out_dir=None, lo=0.10, hi=0.90,
          gap_mk=None, fee_mk=None) -> dict:
    """The three tables of this module on the extracted tables of a record; prints them and writes
    `out_json`. The panel and the event tables give the groups of hand-operated accounts and the rows of
    the sales and additions."""
    from . import cost as _cost
    from . import size as _size
    out = Path(out_dir) if out_dir else Path(record_dir) / "cp"
    p = _cost.panel_rows(panel_glob, acct_glob, mkid, px, lo, hi, gap_mk, fee_mk)
    ad = p.ad.to_numpy()
    on_sale_day = (np.bincount(ad, weights=p.sold_tk.to_numpy(float)) > 0)[ad]
    D = _cost._own_measure(p[(p.cls == "human").to_numpy() & on_sale_day])
    thirds = _cost._thirds(D) if len(D) >= 3 * _cost.MIN_ACCOUNTS else None
    keep = ((p.sold_tk == 1) | (p.add_tk == 1)) & p.cls.isin(["human", "automated"])
    rows = p.loc[keep, ["wid", "cidc", "d", "side", "gain", "sold_tk", "add_tk", "ctok", "wtok", "r7", "stok",
                        "atok", "cls"]].reset_index(drop=True)
    rows["cls"] = rows.cls.astype(str)
    del p, ad, on_sale_day, keep
    gc.collect()
    con = connect(memory_limit="4GB", threads=6)
    human = con.sql(f"SELECT wid FROM read_parquet('{sql_path(acct_glob)}') WHERE cls='human'").df().wid
    stake = _size.account_sizes(ev_glob).stake.reindex(human).dropna()
    groups, edges = _size.size_groups(stake)
    _marks(con, record_dir, out, px, mkid)
    res = {"classes": class_table(con, out)}
    f = out / "fees.parquet"
    if f.exists():
        fees = con.sql(f"""SELECT {SIDE_SQL.format('f.tp')} a, sum(f.usd) usd, sum(f.fee) fee,
                                  coalesce(sum(f.fee) FILTER (WHERE m.pay IS NOT NULL), 0) fee_res
                           FROM '{sql_path(f)}' f JOIN marks m USING(mid, d) GROUP BY 1 ORDER BY 1""").fetchall()
        res["fees"] = {SIDES[a]: {"usd": u, "fee": fe, "fee_in_markets_with_a_winner": fr}
                       for a, u, fe, fr in fees}
        print("== fees on the orders sent ==")
        for a, u, fe, fr in fees:
            tot = res["classes"]["class_total"].get(SIDES[a], {}).get("res")
            print(f"   {SIDES[a]:13s} {fe:,.0f} dollars, {100 * fe / u:.2f}% of the dollars of its orders"
                  + (f"; gain at the payoff after fees {tot['gain'] - fr:+,.0f} dollars" if tot else ""))
    res["hand_operated"] = account_tables(con, out, thirds, groups, _size._ranges(edges))
    res["hand_operated"]["size_edges"] = [float(e) for e in edges]
    if thirds is not None:
        res["hand_operated"]["own_measure"] = {"accounts": len(D), "mean_by_third": [
            float(D[thirds.index[thirds == k]].mean()) for k in range(3)]}
    res["decisions"] = decision_tables(con, out, rows, thirds)
    if fee_mk:
        # The first record: in the markets that charged a fee the gains leave out a cost that the archive
        # does not store, so the two kinds of market are also reported apart.
        fee = (f"mid IN (SELECT i.mid FROM '{sql_path(fee_mk)}' k JOIN '{sql_path(mkid)}' i USING(cid) "
               "WHERE k.n_fee > 0)")
        res["by_fee"] = {}
        for name, cond in (("markets without a fee", "NOT " + fee), ("markets with a fee", fee)):
            print(f"\n################ {name} ################")
            _marks(con, record_dir, out, px, mkid, cond)
            res["by_fee"][name] = {"classes": class_table(con, out),
                                   "hand_operated": account_tables(con, out, thirds, groups,
                                                                   _size._ranges(edges))}
    con.close()
    res = _cost._clean(res)
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1)
    return res
