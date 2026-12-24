"""What the patterns cost the accounts that show them, and why: four tests on the stored tables.

The three families of tests (`panel`, `events`, `rounds`) show what accounts do. A pattern can cost money
in four ways, and each has its own test here.

  drift      Selling positions in gain and keeping positions in loss costs money when prices keep moving the
             way they moved: the position sold would have gained, the one kept goes on losing.
             `panel_tests` measures the return of a position from the close of a day to resolution, and over
             the next `HORIZON` days, for positions in gain and in loss, sold or kept. Under prices that
             are probabilities every one of these means is zero.
  execution  The return above starts at the closing price, so it leaves out what the sale itself costs.
             `panel_tests` puts the price received on a sale by own order against the closing price of the
             day, the price `HORIZON` days later and the payoff, and adds the fee where one was charged
             (`order_fees`); the same for shares added by own order, which gives the return of shares
             added to a position in loss.
  volume     Betting more after a win costs what the extra bets lose. `volume_tests` takes the bets an
             account opens in the seven days after one of its bets settled and puts their number, the
             dollars staked, the dollars won or lost at resolution and the fee on whether the settled bet
             won, with the controls of `events.tests`.
  accounts   A cost carried by a minority is hidden in an average. `panel_tests` and `round_tests` put each
             account's own measure of a pattern against its own returns and give the cost by third of that
             measure. Every cost is also expressed as a share of the price of the share, so that an
             interval in cents can be read as a return.

All returns are per share of the side held unless a line says dollars. Standard errors are clustered by
market (or round) and by account. Nothing here changes a stored table.
"""
from __future__ import annotations

import glob
import json
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

from . import AMOUNT_DECIMALS, CLASS_NAMES, DAY, PAYOFF1_SQL, PRICE_DECIMALS, connect, sql_path
from . import panel as _panel
from .estimators import fe_ols, mean_se, ols_lean, wls
from .events import GAP_EDGES, SHIFT, SKILL, STAKE_WINDOW, _price_bins
from .records import V2_EXCHANGES

HORIZON = 7                    # days ahead of the short-horizon return
BAND = (0.05, 0.95)            # prices of the side held for which a return in percent of the price is taken
MIN_ROWS = 300                 # fewest rows for which an estimate is reported
MIN_AT_RISK = 10               # positions in gain, and in loss, at risk on sale days for an account's own measure
MIN_ROUND_BETS = 20            # round bets for an account's own share of bets with the last result
MIN_ACCOUNTS = 30              # fewest accounts for which the split in thirds is reported
MIN_EVENTS = 1000              # fewest settled bets of a group for which the volume test is run
WINSOR = 0.999                 # dollar amounts are also reported with the tails clipped at this quantile
PRICE_EDGES = np.round(np.arange(0.1, 1.0, 0.1), 1)       # bins of the price of the side held
PANEL_CLASSES = ("human", "automated", "occasional")
EVENT_GROUPS = (("human", 0), ("occasional", 2), ("automated", 1))
GROUPS4 = ("winner sold", "winner kept", "loser sold", "loser kept")
PAIRS = (("winner sold", "loser kept"), ("winner sold", "winner kept"), ("loser sold", "loser kept"))


# ------------------------------------------------------------------------------------- fees, second record
def order_fees(tape_dir, conditions, record_dir, out_days=None, out_bets=None, classes=(0, 1, 2),
               memory_limit="6GB", threads=6) -> dict:
    """Fees charged on the own orders of the second record, read from the tape.

    For every match the tape holds one summary row of the order that took liquidity: its `maker` field is
    the account that sent the order and `fee_raw` the fee charged on it, in millionths of a dollar. The
    trade table of the record is built from the other rows, so the fee is fetched here. Two tables are
    written in `record_dir`:

      fee_days.parquet  one row per (wid, cid, d, sgn): the own orders of an account in a market on a day
                        that moved its exposure to the first outcome in the direction `sgn`, for the
                        account-day-markets of the decision panel with a sale or an addition by own order;
                        columns n (orders), sh (shares), usd, fee, pe (mean price of the first outcome)
      fee_bets.parquet  one row per (wid, mid): the own orders in the direction of a bet during its first
                        hour, for the settled bets of the account classes `classes`; columns n, sh, usd, fee

    A log entry stored twice is counted once (block number and log index identify it)."""
    d = Path(record_dir)
    out_days = Path(out_days) if out_days else d / "fee_days.parquet"
    out_bets = Path(out_bets) if out_bets else d / "fee_bets.parquet"
    g = sql_path(d)
    con = connect(memory_limit=memory_limit, threads=threads, keep_order=False,
                  temp_directory=d / "_spill_fees", max_temp_gb=25)
    # The engine has no row count for the tape and takes it for the smallest table, so left to itself it
    # loads the tape into the hash tables of the joins. The joins are therefore run as written: the tape
    # is read once and looked up in the three small tables.
    con.execute("SET disabled_optimizers='join_filter_pushdown,join_order,build_side_probe_side'")
    src = f"read_parquet('{sql_path(tape_dir)}/blocks=*/part.parquet')"
    exch = ",".join(f"'{e}'" for e in V2_EXCHANGES)
    con.execute(f"CREATE TEMP TABLE acct AS SELECT wallet, wid FROM read_parquet('{g}/c*/acct.parquet')")
    con.execute(f"""CREATE TEMP TABLE tok AS
      WITH k AS (SELECT c.condition_id cid, i.mid, c.token0, c.token1 FROM '{sql_path(conditions)}' c
                 JOIN '{g}/mkid.parquet' i ON i.cid = c.condition_id
                 WHERE NOT c.neg_risk AND c.outcome_slot_count=2 AND c.token0 IS NOT NULL
                   AND c.token1 IS NOT NULL)
      SELECT token0 token_id, cid, mid, 0 oi FROM k UNION ALL SELECT token1, cid, mid, 1 FROM k""")
    # the taking orders of the accounts of the record in its markets; `sgn` as in `records.v2_trades`
    rows = f"""SELECT a.wid, k.cid, k.mid, epoch(x.ts_utc)::BIGINT ts,
                 (CASE WHEN (x.side='BUY') = (k.oi=0) THEN 1 ELSE -1 END)::INT sgn,
                 x.shares sh, x.usdc usd, x.fee_raw / 1e6 fee,
                 CASE WHEN k.oi=0 THEN x.price ELSE 1 - x.price END pe,
                 x.block_number blk, x.evt_index evt
          FROM {src} x JOIN tok k USING(token_id) JOIN acct a ON a.wallet = lower(x.maker)
          WHERE x.exchange IN ({exch}) AND x.event='OrderFilled' AND x.is_taker_order
            AND x.shares > 0"""
    con.execute(f"""CREATE TEMP TABLE kd AS SELECT DISTINCT wid, cid, d
                    FROM read_parquet('{g}/c*/panel.parquet') WHERE sold_tk=1 OR add_tk=1""")
    con.execute(f"""COPY (
      WITH r AS (SELECT DISTINCT ON (t.blk, t.evt) t.*, kd.d
                 FROM ({rows}) t JOIN kd ON kd.wid=t.wid AND kd.cid=t.cid AND kd.d=(t.ts // {DAY})::INT)
      SELECT wid, cid, d, sgn, count(*) n, sum(sh) sh, sum(usd) usd, sum(fee) fee, sum(sh*pe)/sum(sh) pe
      FROM r GROUP BY 1,2,3,4 ORDER BY 1,2,3,4) TO '{sql_path(out_days)}' (FORMAT PARQUET)""")
    nd = con.sql(f"SELECT count(*), sum(n), sum(sh), sum(fee), (SELECT count(*) FROM kd) "
                 f"FROM '{sql_path(out_days)}'").fetchone()
    print(f"fee_days: rows {nd[0]:,}; orders {nd[1]:,}; shares {nd[2]:,.0f}; fee {nd[3]:,.2f} dollars; "
          f"account-day-markets asked for {nd[4]:,}", flush=True)
    cls = ",".join(str(int(c)) for c in classes)
    con.execute(f"""CREATE TEMP TABLE kb AS
      SELECT e.wid, e.mid, e.t0, (CASE WHEN (e.W = 1) = (m.payoff1 = 1) THEN 1 ELSE -1 END)::INT side
      FROM read_parquet('{g}/c*/ev2.parquet') e JOIN '{g}/mkid.parquet' i USING(mid)
      JOIN (SELECT cid, {PAYOFF1_SQL} payoff1 FROM '{g}/mk.parquet') m USING(cid)
      WHERE e.clsc IN ({cls})""")
    con.execute(f"""COPY (
      WITH r AS (SELECT DISTINCT ON (t.blk, t.evt) t.*
                 FROM ({rows}) t JOIN kb ON kb.wid=t.wid AND kb.mid=t.mid
                 WHERE t.ts BETWEEN kb.t0 AND kb.t0 + {STAKE_WINDOW} AND t.sgn = kb.side)
      SELECT wid, mid, count(*) n, sum(sh) sh, sum(usd) usd, sum(fee) fee
      FROM r GROUP BY 1,2 ORDER BY 1,2) TO '{sql_path(out_bets)}' (FORMAT PARQUET)""")
    nb = con.sql(f"SELECT count(*), sum(n), sum(usd), sum(fee), (SELECT count(*) FROM kb) "
                 f"FROM '{sql_path(out_bets)}'").fetchone()
    print(f"fee_bets: rows {nb[0]:,}; orders {nb[1]:,}; dollars {nb[2]:,.0f}; fee {nb[3]:,.2f} dollars; "
          f"settled bets asked for {nb[4]:,}", flush=True)
    con.close()
    shutil.rmtree(d / "_spill_fees", ignore_errors=True)
    return {"fee_days": int(nd[0]), "asked_days": int(nd[4]), "fee_bets": int(nb[0]),
            "asked_bets": int(nb[4])}


# ------------------------------------------------------------------------------------------------ helpers
def _ci(b, se, scale=100.0, digits=2) -> str:
    """An estimate with its 95% interval, as text; in cents (or percent) when scale is 100."""
    if b is None or not np.isfinite(b):
        return "n/a"
    b, s = b * scale, (se if np.isfinite(se) else float("nan")) * scale
    return f"{b:+.{digits}f} [{b - 1.96 * s:+.{digits}f}, {b + 1.96 * s:+.{digits}f}]"


def _mean(d, y, w=None) -> dict | None:
    """Mean of column `y` over the rows of `d` with its standard error clustered by market and account."""
    m, se, n = mean_se(d[y].to_numpy(float), cl=d.cidc.to_numpy(), cl2=d.wid.to_numpy(),
                       w=None if w is None else d[w].to_numpy(float))
    return {"b": m, "se": se, "n": n} if n >= MIN_ROWS else None


def _diff(d, y, x, controls=None, w=None) -> dict | None:
    """Mean of `y` where the 0/1 column `x` is one minus where it is zero, clustered by market and account.
    `controls`: further columns of the regression (array); `w`: column of weights."""
    xv = d[x].to_numpy(float)
    ok = np.isfinite(d[y].to_numpy(float))
    if ok.sum() < MIN_ROWS or len(np.unique(xv[ok])) < 2:
        return None
    X = xv[:, None] if controls is None else np.column_stack([xv, controls])
    if w is None:
        r = fe_ols(d[y], X, cl=d.cidc, cl2=d.wid)
    else:
        r = wls(d[y], X, w=d[w], cl=d.cidc.to_numpy(), cl2=d.wid.to_numpy())
    return {"b": r["coef"]["x0"], "se": r["se"]["x0"], "n": r["n"]}


def _price_dummies(ctok) -> np.ndarray:
    """Dummy variables of the bins of the price of the side held (the lowest bin is the base)."""
    b = np.searchsorted(PRICE_EDGES, np.round(np.asarray(ctok, float), PRICE_DECIMALS), "left")
    return np.column_stack([(b == j).astype(float) for j in range(1, len(PRICE_EDGES) + 1)])


def _four(d, y) -> dict:
    """Means of `y` in the four groups (in gain or in loss, sold or kept) and the three contrasts."""
    out = {"means": {}, "n": {}}
    for g in GROUPS4:
        dd = d[d.grp == g]
        m = _mean(dd, y)
        out["n"][g] = len(dd)
        if m:
            out["means"][g] = [m["b"], m["se"]]
    for a, b in PAIRS:
        dd = d[d.grp.isin([a, b])]
        if dd.grp.nunique() < 2 or len(dd) < MIN_ROWS:
            continue
        r = fe_ols(dd[y], (dd.grp == a).to_numpy(float), cl=dd.cidc, cl2=dd.wid, names=["x"])
        out[f"{a}|{b}"] = [r["coef"]["x"], r["se"]["x"], r["n"]]
    return out


def _clean(o):
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items() if k != "V"}
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


# ----------------------------------------------------------------------------------- the decision panel
def panel_rows(panel_glob, acct_glob, mkid, px, lo=0.10, hi=0.90, gap_mk=None, fee_mk=None,
               fees=None) -> pd.DataFrame:
    """The rows of `panel.load` for the three classes of interest, with what the cost tests add.

      ctok, wtok   price of the side held at the close of the day, and its payoff (missing when the market
                   is not resolved)
      r, rr        return per share from that close to resolution, and the same as a share of `ctok` when
                   `ctok` is inside `BAND`
      r7, rr7      the same up to `HORIZON` days later: the last price by then, or the payoff when the
                   market's last trade is earlier and its winner is known
      stok, atok   price received per share sold, and paid per share added, by own order that day
      fee_sell, fee_add   fee per share on those orders (second record, with `fees` = fee_days.parquet)
      val          dollars held at the close: shares times `ctok`
      grp          'winner sold', 'winner kept', 'loser sold', 'loser kept' (sold = sold by own order)"""
    p = _panel.load(panel_glob, acct_glob, mkid, lo, hi, gap_mk, fee_mk,
                    extra=("q", "d_end", "add_pe"))
    p = p[p.cls.isin(PANEL_CLASSES)].reset_index(drop=True)
    long = p.side.to_numpy() > 0
    pc, pay = p.p_close.to_numpy(float), p.payoff1.to_numpy(float)
    p["ctok"] = np.where(long, pc, 1 - pc)
    p["wtok"] = np.where(long, pay, 1 - pay)
    p["r"] = p.wtok - p.ctok
    # the price HORIZON days later, one lookup per market-day
    key = p.cidc.to_numpy(np.int64) * 100000 + p.d.to_numpy(np.int64)
    uk, inv = np.unique(key, return_inverse=True)
    con = connect(memory_limit="3GB", threads=4)
    con.register("k", pd.DataFrame({"i": np.arange(len(uk)), "mid": (uk // 100000).astype(np.int32),
                                    "d7": (uk % 100000 + HORIZON).astype(np.int32)}))
    x = con.sql(f"""SELECT k.i, x.p FROM k ASOF LEFT JOIN
        (SELECT i.mid, x.d, x.p FROM '{sql_path(px)}' x JOIN '{sql_path(mkid)}' i USING(cid)) x
        ON k.mid = x.mid AND k.d7 >= x.d ORDER BY k.i""").df()
    assert len(x) == len(uk) and (x.i.to_numpy() == np.arange(len(uk))).all() and x.p.notna().all()
    p7 = x.p.to_numpy(float)[inv]
    v7 = np.where(np.isfinite(pay) & (p.d.to_numpy() + HORIZON > p.d_end.to_numpy()), pay, p7)
    p["r7"] = np.where(long, v7, 1 - v7) - p.ctok
    und = (np.round(p.ctok.to_numpy(), PRICE_DECIMALS) >= BAND[0]) \
        & (np.round(p.ctok.to_numpy(), PRICE_DECIMALS) <= BAND[1])
    p["rr"] = np.where(und, p.r / p.ctok, np.nan)
    p["rr7"] = np.where(und, p.r7 / p.ctok, np.nan)
    # the prices of the day's own orders are stored in single precision: rounded to six decimals
    for col, src, flag in (("stok", "sell_pe", "sold_tk"), ("atok", "add_pe", "add_tk")):
        v = np.round(p[src].to_numpy(np.float64), AMOUNT_DECIMALS)
        p[col] = np.where(p[flag].to_numpy() == 1, np.where(long, v, 1 - v), np.nan)
    p["val"] = np.abs(p.q.to_numpy(float)) * p.ctok
    p["grp"] = np.where(p.gain == 1, np.where(p.sold_tk == 1, GROUPS4[0], GROUPS4[1]),
                        np.where(p.sold_tk == 1, GROUPS4[2], GROUPS4[3]))
    p["fee_sell"] = np.nan
    p["fee_add"] = np.nan
    if fees:
        f = con.sql(f"""SELECT f.wid::BIGINT wid, i.mid::BIGINT cidc, f.d::BIGINT d, f.sgn::BIGINT sgn,
                               f.fee / f.sh fee_ps
                        FROM '{sql_path(fees)}' f JOIN '{sql_path(mkid)}' i USING(cid) WHERE f.sh > 0""").df()
        for col, flag, sign in (("fee_sell", "sold_tk", -1), ("fee_add", "add_tk", 1)):
            m = p[flag].to_numpy() == 1
            k = pd.DataFrame({"wid": p.wid.to_numpy(np.int64)[m], "cidc": p.cidc.to_numpy(np.int64)[m],
                              "d": p.d.to_numpy(np.int64)[m],
                              "sgn": sign * p.side.to_numpy(np.int64)[m]})
            got = k.merge(f, on=["wid", "cidc", "d", "sgn"], how="left")
            assert len(got) == len(k)
            p.loc[m, col] = got.fee_ps.to_numpy()
    con.close()
    return p.drop(columns=["q", "d_end", "sell_pe", "add_pe", "p_close", "p_prev", "avgc", "payoff1"])


def _drift(d) -> dict:
    """Return after the close for positions in gain against positions in loss (all position-days of resolved
    markets): means, difference, difference among positions of the same price, slope on the size of the
    gain, and the difference per dollar held."""
    out = {"n": len(d), "gain_share": float(d.gain.mean()), "price": float(d.ctok.mean())}
    bins = _price_dummies(d.ctok.to_numpy())
    for name, y in (("to resolution, cents", "r"), (f"next {HORIZON} days, cents", "r7"),
                    ("to resolution, percent of the price", "rr"),
                    (f"next {HORIZON} days, percent of the price", "rr7")):
        o = {"gain": _mean(d[d.gain == 1], y), "loss": _mean(d[d.gain == 0], y),
             "diff": _diff(d, y, "gain"), "diff_same_price": _diff(d, y, "gain", controls=bins)}
        sl = fe_ols(d[y], d[["g"]].to_numpy(float), cl=d.cidc, cl2=d.wid, names=["g"])
        o["slope_per_10_cents"] = {"b": sl["coef"]["g"] * 0.1, "se": sl["se"]["g"] * 0.1, "n": sl["n"]}
        out[name] = o
        print(f"   {name:42s} in gain {_ci(*_bs(o['gain']))} | in loss {_ci(*_bs(o['loss']))} | "
              f"gain minus loss {_ci(*_bs(o['diff']))} | at the same price "
              f"{_ci(*_bs(o['diff_same_price']))} | per 10 cents of gain "
              f"{_ci(*_bs(o['slope_per_10_cents']))}")
    out["per dollar held, percent"] = {"to resolution": _diff(d, "rr", "gain", w="val"),
                                       f"next {HORIZON} days": _diff(d, "rr7", "gain", w="val")}
    print(f"   weighted by the dollars held: gain minus loss to resolution "
          f"{_ci(*_bs(out['per dollar held, percent']['to resolution']))} percent")
    return out


def _bs(o):
    return (o["b"], o["se"]) if o else (None, None)


def _sold_kept(d) -> dict:
    """The four groups on the rows of `d`, in cents, in percent of the price and per dollar held, and the
    interaction: (winner sold minus winner kept) minus (loser sold minus loser kept). The returns are
    those after the close, so a negative difference between sold and kept means the sale was well timed."""
    out = {"cents": _four(d, "r"), "percent": _four(d, "rr"), f"cents, {HORIZON} days": _four(d, "r7")}
    ws_lk = d[d.grp.isin([GROUPS4[0], GROUPS4[3]])].assign(ws=lambda t: (t.grp == GROUPS4[0]).astype(float))
    out["winner sold|loser kept, per dollar held, percent"] = _diff(ws_lk, "rr", "ws", w="val")
    out["price"] = {g: float(d.ctok[d.grp == g].mean()) for g in GROUPS4 if (d.grp == g).any()}
    if len(d) >= MIN_ROWS and all((d.grp == g).any() for g in GROUPS4):
        X = np.column_stack([d.gain, d.sold_tk, d.gain * d.sold_tk]).astype(float)
        r = fe_ols(d.r, X, cl=d.cidc, cl2=d.wid, names=["gain", "sold", "gain_sold"])
        out["interaction"] = [r["coef"]["gain_sold"], r["se"]["gain_sold"], r["n"]]
    c = out["cents"]
    print("   means, cents: " + ", ".join(f"{g} {_ci(*v)} (n={c['n'][g]:,})"
                                          for g, v in c["means"].items()))
    for a, b in PAIRS:
        k = f"{a}|{b}"
        if k in c:
            pct = out["percent"].get(k)
            print(f"   {a} minus {b}: {_ci(*c[k][:2])} cents"
                  + (f"; {_ci(*pct[:2])} percent of the price" if pct else "")
                  + (f"; next {HORIZON} days {_ci(*out[f'cents, {HORIZON} days'][k][:2])} cents"
                     if k in out[f"cents, {HORIZON} days"] else ""))
    if "interaction" in out:
        print(f"   sold minus kept, positions in gain minus positions in loss: "
              f"{_ci(*out['interaction'][:2])} cents")
    return out


def _execution(d, sold: bool) -> dict:
    """Own-order sales (`sold`) or additions of the rows of `d`: the price of the order against the close
    of the day, the price `HORIZON` days later and the payoff, by state of the position.

    Sales: positive numbers are what the seller left on the table per share (value minus price received).
    Additions: `to resolution` is the return per share added (payoff minus price paid)."""
    px = "stok" if sold else "atok"
    fee = "fee_sell" if sold else "fee_add"
    s = d[np.isfinite(d[px].to_numpy())].copy()
    sgn = 1.0 if sold else -1.0
    s["x_close"] = sgn * (s.ctok - s[px])                  # sale: close minus price; addition: paid minus close
    s["x7"] = (s.r7 + s.ctok) - s[px]                      # value HORIZON days later minus the order's price
    s["x_res"] = s.wtok - s[px]                            # payoff minus the order's price
    inb = (np.round(s[px].to_numpy(), AMOUNT_DECIMALS) >= BAND[0]) \
        & (np.round(s[px].to_numpy(), AMOUNT_DECIMALS) <= BAND[1])
    s["x_res_pct"] = np.where(inb, s.x_res / s[px], np.nan)
    s["x_close_pct"] = np.where(inb, s.x_close / s[px], np.nan)
    s["fee_pct"] = np.where(inb, s[fee] / s[px], np.nan)
    s["net"] = s.x_res + sgn * s[fee]                      # sale: left on the table plus fee; addition: return minus fee
    out = {"n": len(s), "price": float(s[px].mean()),
           "at_the_closing_price": float((np.abs(s.x_close) < 10 ** -AMOUNT_DECIMALS).mean()) if len(s) else None,
           "fee_found": float(np.isfinite(s[fee]).mean()) if len(s) else None}
    cols = [("close", "x_close"), ("close, percent", "x_close_pct"), (f"{HORIZON} days", "x7"),
            ("resolution", "x_res"), ("resolution, percent", "x_res_pct"), ("fee", fee),
            ("fee, percent", "fee_pct"), ("resolution with the fee", "net")]
    for st, m in (("all", np.ones(len(s), bool)), ("in gain", s.gain.to_numpy() == 1),
                  ("in loss", s.gain.to_numpy() == 0)):
        dd = s[m]
        out[st] = {"n": len(dd), "price": float(dd[px].mean()) if len(dd) else None}
        for name, y in cols:
            mm = _mean(dd, y)
            if mm:
                out[st][name] = [mm["b"], mm["se"], mm["n"]]
        o = out[st]
        what = ("close minus price received" if sold else "price paid minus close")
        res = ("payoff minus price received" if sold else "payoff minus price paid")
        print(f"   {st:8s} n={len(dd):,} mean price {o['price'] if o['price'] is None else round(o['price'], 3)} | "
              f"{what} {_ci(*o.get('close', [None, None])[:2])} | {HORIZON} days later "
              f"{_ci(*o.get(f'{HORIZON} days', [None, None])[:2])} | {res} "
              f"{_ci(*o.get('resolution', [None, None])[:2])} cents, "
              f"{_ci(*o.get('resolution, percent', [None, None])[:2])} percent"
              + (f" | fee {_ci(*o['fee'][:2])} cents, {_ci(*o['fee, percent'][:2])} percent; "
                 f"with the fee {_ci(*o['resolution with the fee'][:2])}" if "fee" in o else ""))
    for name, y in (("close", "x_close"), ("resolution", "x_res"), ("resolution, percent", "x_res_pct"),
                    ("resolution with the fee", "net")):
        df = _diff(s, y, "gain" if sold else "loss")
        if df:
            out[("gain minus loss, " if sold else "loss minus gain, ") + name] = [df["b"], df["se"], df["n"]]
    k = ("gain minus loss, " if sold else "loss minus gain, ") + "resolution"
    if k in out:
        print(f"   {k}: {_ci(*out[k][:2])} cents")
    return out


def _own_measure(sd) -> pd.Series:
    """Each account's proportion of gains realised minus its proportion of losses realised, on its days
    with a sale by own order; accounts with at least `MIN_AT_RISK` positions in gain and as many in loss."""
    a = pd.DataFrame({"wid": sd.wid.to_numpy(), "PG": sd.gain.to_numpy(float),
                      "PL": 1 - sd.gain.to_numpy(float),
                      "RG": (sd.gain * sd.sold_tk).to_numpy(float),
                      "RL": ((1 - sd.gain) * sd.sold_tk).to_numpy(float)}).groupby("wid").sum()
    a = a[(a.PG >= MIN_AT_RISK) & (a.PL >= MIN_AT_RISK)]
    return (a.RG / a.PG - a.RL / a.PL).rename("D")


def _thirds(x: pd.Series) -> pd.Series:
    """Third (0, 1, 2) of each account by its value; ties are split by the account id."""
    rk = x.sort_index().rank(method="first")
    return pd.Series(np.minimum((rk - 1) * 3 // len(rk), 2).astype(int), index=rk.index, name="third")


def _accounts(d, sd, ev_glob=None) -> dict:
    """Is the cost carried by the accounts that show the pattern most? `d`: resolved position-days of one
    class; `sd`: its rows on days with a sale by own order (resolved or not).

    The measure of an account and the returns compared across accounts come from the same days. Under
    `split` both comparisons are repeated with the measure from the even days and the returns from the
    odd days, and the other way round."""
    D = _own_measure(sd)
    out = {"accounts": len(D)}
    if len(D) < MIN_ACCOUNTS:
        return out
    third = _thirds(D)
    out.update(mean=float(D.mean()), median=float(D.median()), share_above_zero=float((D > 0).mean()))
    q = sd[np.isfinite(sd.r.to_numpy()) & sd.wid.isin(D.index)].copy()
    q["D"] = D.reindex(q.wid).to_numpy()
    q["third"] = third.reindex(q.wid).to_numpy()
    out["thirds"] = {}
    print(f"   accounts with their own measure {len(D):,}: mean {D.mean():+.3f}, median {D.median():+.3f}, "
          f"above zero {(D > 0).mean():.3f}")
    for t, nm in enumerate(("lowest third", "middle third", "highest third")):
        qq = q[q.third == t]
        f4 = _four(qq, "r")
        s = qq[np.isfinite(qq.stok.to_numpy())]
        left = _mean(s.assign(x=s.wtok - s.stok), "x")
        o = {"accounts": int((third == t).sum()), "measure": float(D[third == t].mean()),
             "winner sold|loser kept": f4.get(f"{GROUPS4[0]}|{GROUPS4[3]}"),
             "payoff minus price received": [left["b"], left["se"], left["n"]] if left else None,
             "return of all positions": None}
        dd = d[d.wid.isin(third.index[third == t])]
        m = _mean(dd, "r")
        if m:
            o["return of all positions"] = [m["b"], m["se"], m["n"]]
        out["thirds"][nm] = o
        wl = o["winner sold|loser kept"]
        print(f"   {nm:14s} accounts {o['accounts']:,} measure {o['measure']:+.3f} | winner sold minus "
              f"loser kept {_ci(*(wl[:2] if wl else (None, None)))} cents | payoff minus price received "
              f"on its sales {_ci(*(o['payoff minus price received'] or [None, None])[:2])} | return of "
              f"all its positions {_ci(*(o['return of all positions'] or [None, None])[:2])}")
    # highest against lowest third, from one regression
    e = q[q.grp.isin([GROUPS4[0], GROUPS4[3]]) & (q.third != 1)]
    if len(e) >= MIN_ROWS and e.grp.nunique() == 2 and e.third.nunique() == 2:
        ws, top = (e.grp == GROUPS4[0]).to_numpy(float), (e.third == 2).to_numpy(float)
        r = fe_ols(e.r, np.column_stack([ws, top, ws * top]), cl=e.cidc, cl2=e.wid,
                   names=["ws", "top", "ws_top"])
        out["highest_minus_lowest"] = [r["coef"]["ws_top"], r["se"]["ws_top"], r["n"]]
        print(f"   winner sold minus loser kept, highest third minus lowest: "
              f"{_ci(*out['highest_minus_lowest'][:2])} cents")
    # the return of every position of an account on the account's own measure
    dd = d[d.wid.isin(D.index)]
    if len(dd) >= MIN_ROWS:
        r = fe_ols(dd.r, D.reindex(dd.wid).to_numpy()[:, None], cl=dd.cidc, cl2=dd.wid, names=["D"])
        out["positions_on_measure"] = [r["coef"]["D"] * 0.1, r["se"]["D"] * 0.1, r["n"]]
        print(f"   return of a position to resolution per 10 points of the account's measure: "
              f"{_ci(*out['positions_on_measure'][:2])} cents")
    # The same two comparisons with the measure of an account taken on one half of the days and the
    # returns on the other half, so that no position-day enters both.
    out["split"] = {}
    even_sd, even_d = sd.d.to_numpy() % 2 == 0, d.d.to_numpy() % 2 == 0
    for nm, ms, md in (("measure on even days, returns on odd days", even_sd, even_d),
                       ("measure on odd days, returns on even days", ~even_sd, ~even_d)):
        Dh = _own_measure(sd[ms])
        o = {"accounts": len(Dh)}
        out["split"][nm] = o
        if len(Dh) < MIN_ACCOUNTS:
            continue
        th = _thirds(Dh)
        e = sd[~ms]
        e = e[np.isfinite(e.r.to_numpy()) & e.wid.isin(Dh.index)
              & e.grp.isin([GROUPS4[0], GROUPS4[3]])]
        t = th.reindex(e.wid).to_numpy()
        e, t = e[t != 1], t[t != 1]
        if len(e) >= MIN_ROWS and e.grp.nunique() == 2 and len(np.unique(t)) == 2:
            ws, top = (e.grp == GROUPS4[0]).to_numpy(float), (t == 2).astype(float)
            r = fe_ols(e.r, np.column_stack([ws, top, ws * top]), cl=e.cidc, cl2=e.wid,
                       names=["ws", "top", "ws_top"])
            o["highest_minus_lowest"] = [r["coef"]["ws_top"], r["se"]["ws_top"], r["n"]]
        dd = d[~md]
        dd = dd[dd.wid.isin(Dh.index)]
        if len(dd) >= MIN_ROWS:
            r = fe_ols(dd.r, Dh.reindex(dd.wid).to_numpy()[:, None], cl=dd.cidc, cl2=dd.wid, names=["D"])
            o["positions_on_measure"] = [r["coef"]["D"] * 0.1, r["se"]["D"] * 0.1, r["n"]]
        print(f"   {nm} (accounts {len(Dh):,}): winner sold minus loser kept, highest third minus "
              f"lowest {_ci(*o.get('highest_minus_lowest', [None, None])[:2])} cents; return of a "
              f"position per 10 points of the measure "
              f"{_ci(*o.get('positions_on_measure', [None, None])[:2])} cents")
    if ev_glob:
        con = connect(memory_limit="3GB", threads=4)
        con.register("dm", D.reset_index().astype({"wid": np.int32}))
        e = con.sql(f"""SELECT e.wid, e.mid, e.W::DOUBLE W, e.c_tok, exp(e.ls::DOUBLE) stake, dm.D
                        FROM read_parquet('{sql_path(ev_glob)}') e JOIN dm USING(wid)
                        WHERE NOT e.updown""").df()
        con.close()
        if len(e) >= MIN_ROWS:
            e["ret"] = e.W - e.c_tok
            c = e.c_tok.to_numpy(float)
            X = np.column_stack([e.D.to_numpy(float), c] + _price_bins(c))
            r = ols_lean(e.ret.to_numpy(float), X, e.wid.to_numpy(), e.mid.to_numpy(),
                         names=["D"] + [f"x{j}" for j in range(7)], pair_unique=True)
            out["bets_on_measure"] = [r["coef"]["D"] * 0.1, r["se"]["D"] * 0.1, r["n"]]
            a = e.groupby("wid").agg(ret=("ret", "mean"), n=("ret", "size"), D=("D", "first"))
            a = a[a.n >= MIN_AT_RISK]
            rho = spearmanr(a.D, a.ret)
            out["accounts_rank_correlation"] = [float(rho.statistic), float(rho.pvalue), len(a)]
            print(f"   return per share of a settled bet per 10 points of the account's measure: "
                  f"{_ci(*out['bets_on_measure'][:2])} cents (bets {r['n']:,}); rank correlation between "
                  f"accounts of the measure and the mean return of their bets {rho.statistic:+.3f} "
                  f"(p={rho.pvalue:.3g}, accounts {len(a):,})")
    return out


def panel_tests(panel_glob, acct_glob, mkid, px, out_json, lo=0.10, hi=0.90, gap_mk=None, fee_mk=None,
                fees=None, ev_glob=None) -> dict:
    """Drift, execution cost and the spread across accounts on the decision panel; prints the tables and
    writes `out_json`. `fees`: fee_days.parquet of `order_fees` (second record); `ev_glob`: the event
    tables, for the returns of each account's settled bets."""
    p = panel_rows(panel_glob, acct_glob, mkid, px, lo, hi, gap_mk, fee_mk, fees)
    res = {"band": [lo, hi], "rows": len(p), "horizon_days": HORIZON, "fees": bool(fees)}
    print(f"panel rows {len(p):,} in band [{lo},{hi}] for {', '.join(PANEL_CLASSES)}; "
          f"resolved {int(np.isfinite(p.wtok).sum()):,}")
    ad = p.ad.to_numpy()
    on_sale_day = (np.bincount(ad, weights=p.sold_tk.to_numpy(float)) > 0)[ad]
    for key in ("drift", "sold_kept", "sale_days", "sales", "additions", "accounts"):
        res[key] = {}
    for c in PANEL_CLASSES:
        m = (p.cls == c).to_numpy()
        d = p[m & np.isfinite(p.wtok.to_numpy())]
        if len(d) < MIN_ROWS:
            continue
        sd_all = p[m & on_sale_day]
        sd = sd_all[np.isfinite(sd_all.wtok.to_numpy())]
        print(f"\n######## {c}: position-days {int(m.sum()):,}, in resolved markets {len(d):,}, "
              f"of which on days with a sale by own order {len(sd):,}")
        print("== 1. Return after the close, positions in gain against positions in loss "
              "(all position-days, resolved markets) ==")
        res["drift"][c] = _drift(d)
        # A market that resolves early has often resolved because its event happened, so the markets
        # with a known winner are not a random part of the record. The seven-day return needs no
        # winner: here it is on every position-day.
        res["drift"][c][f"next {HORIZON} days, cents, markets with or without a winner"] = every = {
            "n": int(m.sum()), "gain": _mean(p[m & (p.gain == 1).to_numpy()], "r7"),
            "loss": _mean(p[m & (p.gain == 0).to_numpy()], "r7"), "diff": _diff(p[m], "r7", "gain"),
            "diff_same_price": _diff(p[m], "r7", "gain", controls=_price_dummies(p.ctok.to_numpy()[m]))}
        print(f"   next {HORIZON} days, cents, markets with or without a winner (n={int(m.sum()):,}): in "
              f"gain {_ci(*_bs(every['gain']))} | in loss {_ci(*_bs(every['loss']))} | gain minus loss "
              f"{_ci(*_bs(every['diff']))} | at the same price {_ci(*_bs(every['diff_same_price']))}")
        print("== 1b. Sold or kept, all position-days ==")
        res["sold_kept"][c] = _sold_kept(d)
        print("== 1c. Sold or kept, days with a sale by own order (the comparison of the main tests) ==")
        res["sale_days"][c] = _sold_kept(sd)
        print("== 2. Sales by own order: what the seller left on the table per share ==")
        res["sales"][c] = _execution(p[m], sold=True)
        print("== 2b. Shares added by own order: price paid and return per share added ==")
        res["additions"][c] = _execution(p[m], sold=False)
        if c != "occasional":
            print("== 4. By the account's own proportion of gains realised minus losses realised ==")
            res["accounts"][c] = _accounts(d, sd_all, ev_glob)
    res = _clean(res)
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1)
    return res


# ---------------------------------------------------------------------------------------- after a bet settles
def window_sums(wid, t0, lo, hi, cols: dict) -> dict:
    """For every bet, sums over the other bets of the same account placed after `lo` and up to `hi`.

    wid, t0: account and time of each bet, sorted by account and time; lo, hi: the window of each bet;
    cols: named arrays to sum. Returns the count under 'n' and one array per name."""
    w = np.asarray(wid, np.int64)
    t0 = np.asarray(t0, np.int64)
    key = w * SHIFT + t0
    assert (np.diff(key) >= 0).all(), "bets must be sorted by account and time"
    i_lo = np.searchsorted(key, w * SHIFT + np.asarray(lo, np.int64), "right")
    i_hi = np.searchsorted(key, w * SHIFT + np.asarray(hi, np.int64), "right")
    own = ((t0 > lo) & (t0 <= hi)).astype(float)
    out = {"n": (i_hi - i_lo) - own}
    for k, v in cols.items():
        v = np.asarray(v, float)
        c = np.concatenate([[0.0], np.cumsum(v)])
        out[k] = c[i_hi] - c[i_lo] - own * v
    return out


def later_bets(ev: pd.DataFrame) -> pd.DataFrame:
    """Per settled bet, what the account staked, won and paid in fees on the settled bets it opened in the
    seven days after the settlement (`n7`, `s7`, `g7`, `f7`), and two quantities the outcome of the bet
    cannot have changed: the same sums over the bets it opened in the seven days before the bet itself
    (`n_e`, `s_e`, `f_e`), and the number and winnings of its bets that settled in the seven days before
    the bet was placed (`n_s`, `g_s`).

    The winnings of bets opened shortly before a bet are not used: those bets are still open when it
    settles and often depend on the same news, so they win together with it.

    ev: the settled bets of whole accounts with wid, t0, tau, c_tok, W, ls and fee, sorted by account and
    time. The stake of a bet is exp(ls) dollars; held to resolution it wins stake * (W - c_tok) / c_tok.
    `sf7` is the part of `s7` staked in markets flagged in the column `feemk`."""
    stake = np.exp(ev.ls.to_numpy(np.float64))
    gross = stake * (ev.W.to_numpy(np.float64) - ev.c_tok.to_numpy(np.float64)) / ev.c_tok.to_numpy(np.float64)
    fee = ev.fee.to_numpy(np.float64)
    wid = ev.wid.to_numpy(np.int64)
    t0, tau = ev.t0.to_numpy(np.int64), ev.tau.to_numpy(np.int64)
    post = window_sums(wid, t0, tau, tau + 7 * DAY,
                       {"s": stake, "g": gross, "f": fee, "sf": stake * ev.feemk.to_numpy(np.float64)})
    ent = window_sums(wid, t0, t0 - 7 * DAY, t0, {"s": stake, "f": fee})
    # bets settled after t0 - 7 days and before t0: the same sums with the bets in order of settlement
    o = np.lexsort((tau, wid))
    back = np.empty(len(o), np.int64)
    back[o] = np.arange(len(o))
    done = window_sums(wid[o], tau[o], t0[o] - 7 * DAY, t0[o] - 1, {"g": gross[o]})
    return pd.DataFrame({"stake": stake, "gross": gross, "n7": post["n"], "s7": post["s"], "g7": post["g"],
                         "f7": post["f"], "sf7": post["sf"], "n_e": ent["n"], "s_e": ent["s"],
                         "f_e": ent["f"], "n_s": done["n"][back], "g_s": done["g"][back]}, index=ev.index)


def _winsor(x, q=WINSOR):
    lo, hi = np.quantile(x, [1 - q, q])
    return np.clip(x, lo, hi)


def volume_tests(ev_glob, out_json, fees=None, fee_mk=None, mkid=None) -> dict:
    """What an account stakes, wins and loses on the bets it opens after one of its bets settled, on whether
    that bet won; prints the tables and writes `out_json`.

    The number of later bets, the dollars staked and the fee are estimated four ways: over the seven days
    after the settlement, with the controls of `events.tests` ("after"); over the seven days before the
    bet was placed, where winning can have no effect ("before the bet"); as the difference of the two,
    which removes what an account stakes anyway ("difference"); and that difference with bins of the time
    from the bet to its settlement. Accounts that stake more also win a little more often at a given
    price, so the first is not read alone.

    The dollars won on the later bets are estimated over the seven days after the settlement only. Bets
    opened shortly before a bet often win together with it, so their winnings are no measure of what the
    account would have won anyway. The check for the winnings is another one: the winnings of the bets
    that had settled in the seven days before the bet was placed, which should not depend on its outcome.

    The settled bets are those of `events.tests` outside the short rounds; the later bets are the settled
    bets of the event tables, in any market. `fees`: fee_bets.parquet of `order_fees` (second record);
    the fee of a bet is that of the account's own orders in its first hour, scaled down when those orders
    add up to more than the stake.
    `fee_mk` with `mkid`: table of the markets of the first record that charged a fee; the share of the
    later stakes placed in them is reported, their fee is not."""
    files = sorted(glob.glob(str(ev_glob)))
    if not files:
        raise FileNotFoundError(f"no event table matches {ev_glob}")
    con = connect(memory_limit="3GB", threads=4)
    fee_join = (f"LEFT JOIN (SELECT wid, mid, fee, usd FROM '{sql_path(fees)}') f USING(wid, mid)"
                if fees else "")
    # An account that sells and buys again within the hour has own orders for more than the stake of the
    # bet, which is that of its first position: the fee is then scaled down to the stake.
    fee_col = "coalesce(f.fee * least(1, exp(e.ls::DOUBLE) / f.usd), 0)" if fees else "0"
    flag = (f"(e.mid IN (SELECT i.mid FROM '{sql_path(fee_mk)}' k JOIN '{sql_path(mkid)}' i USING(cid) "
            f"WHERE k.n_fee > 0))" if fee_mk and mkid else "FALSE")
    parts, tot = [], {}
    for f in files:
        ev = con.sql(f"""SELECT e.wid, e.clsc, e.mid, e.updown, e.t0, e.tau, e.c_tok, e.W, e.ls, e.past,
                                e.past1, e.ln_npast, e.n_post7, ({fee_col})::DOUBLE fee, {flag} feemk
                         FROM '{sql_path(f)}' e {fee_join} ORDER BY e.wid, e.t0, e.mid""").df()
        lb = later_bets(ev)
        assert (lb.n7 <= ev.n_post7 + 1e-6).all(), "more settled later bets than later bets"
        ev["gap"] = (ev.tau - ev.t0).astype(np.float64)
        ev = pd.concat([ev.drop(columns=["ls", "tau", "t0", "feemk"]), lb], axis=1)
        for ci, g in ev.groupby("clsc"):           # every settled bet of the class once, rounds included
            t = tot.setdefault(int(ci), np.zeros(4))
            t += [len(g), g.stake.sum(), g.gross.sum(), g.fee.sum()]
        parts.append(ev[~ev.updown].drop(columns=["updown"]))
    con.close()
    ev = pd.concat(parts, ignore_index=True)
    del parts
    res = {"events": len(ev), "fees": bool(fees), "groups": {}}
    print(f"settled bets outside the short rounds: {len(ev):,}; accounts {ev.wid.nunique():,}")
    names = ["W", "c_tok"] + [f"pb{j}" for j in range(6)]

    def reg(A, y, extra=()):
        c = A["c_tok"]
        cols = [A["W"], c, *_price_bins(c), *extra]
        r = ols_lean(np.asarray(y, np.float64), np.column_stack(cols), A["wid"], A["mid"],
                     names=names + [f"x{j}" for j in range(len(extra))], pair_unique=True)
        return [r["coef"]["W"], r["se"]["W"]]

    for name, ci in EVENT_GROUPS:
        e = ev[ev.clsc == ci]
        if len(e) < MIN_EVENTS:
            continue
        A = {k: e[k].to_numpy(np.float64) for k in ["W", "c_tok"]}
        A["wid"], A["mid"] = e.wid.to_numpy(), e.mid.to_numpy()
        skill = [e[k].to_numpy(np.float64) for k in SKILL]
        gi = np.searchsorted(GAP_EDGES, e.gap.to_numpy(np.float64), "right")
        gaps = [(gi == j).astype(np.float64) for j in range(1, len(GAP_EDGES) + 1)]
        won = A["W"] == 1
        o = {"events": len(e), "accounts": int(e.wid.nunique()), "win_rate": float(won.mean()),
             "stake_mean": float(e.stake.mean()), "stake_median": float(e.stake.median())}
        n_all, s_all, g_all, f_all = tot[ci]
        o["all_bets"] = {"bets": int(n_all), "staked": float(s_all), "won": float(g_all),
                         "fee": float(f_all), "return_on_stake": float(g_all / s_all),
                         "fee_on_stake": float(f_all / s_all)}
        s7, g7, f7 = (e[k].to_numpy(np.float64) for k in ("s7", "g7", "f7"))
        s_e, f_e, g_s = (e[k].to_numpy(np.float64) for k in ("s_e", "f_e", "g_s"))
        o["later"] = {
            "bets_after_a_loss": float(e.n7[~won].mean()), "staked_after_a_loss": float(s7[~won].mean()),
            "share_of_all_later_bets": float(e.n7.sum() / e.n_post7.sum()),
            "return_on_stake": float(g7.sum() / s7.sum()), "fee_on_stake": float(f7.sum() / s7.sum()),
            "return_on_stake_after_a_win": float(g7[won].sum() / s7[won].sum()),
            "return_on_stake_after_a_loss": float(g7[~won].sum() / s7[~won].sum()),
            "share_staked_in_fee_markets": float(e.sf7.sum() / s7.sum())}
        o["effect"] = {}
        # amounts the account chose: after the settlement, before the bet, and the difference of the two
        for lab, y, before in (("later settled bets, number", e.n7.to_numpy(np.float64),
                                e.n_e.to_numpy(np.float64)),
                               ("log(1 + dollars staked)", np.log1p(s7), np.log1p(s_e)),
                               ("dollars staked on them", s7, s_e),
                               ("fee on them, dollars", f7, f_e)):
            v = {"after": reg(A, y, skill), "before_the_bet": reg(A, before, skill),
                 "difference": reg(A, y - before), "difference_given_time_to_settle": reg(A, y - before, gaps)}
            if "dollars" in lab and "log" not in lab:
                v["difference_clipped"] = reg(A, _winsor(y - before))
            o["effect"][lab] = v
        # winnings: after the settlement only, next to those of the bets settled before the bet was placed
        for lab, y in (("dollars won on them, before the fee", g7),
                       ("dollars won on them, after the fee", g7 - f7)):
            o["effect"][lab] = {"after": reg(A, y, skill), "after_clipped": reg(A, _winsor(y), skill)}
        o["effect"]["dollars won on the bets settled in the 7 days before the bet"] = {
            "estimate": reg(A, g_s, skill), "estimate_clipped": reg(A, _winsor(g_s), skill)}
        ds = o["effect"]["dollars staked on them"]["difference"][0]
        lt = o["later"]
        o["implied"] = {"extra_stake": ds,
                        "times_return_before_fee": ds * lt["return_on_stake"],
                        "times_return_after_fee": ds * (lt["return_on_stake"] - lt["fee_on_stake"])}
        res["groups"][name] = o
        ab = o["all_bets"]
        feetxt = (lambda x: f"{100 * x:.2f}% of stake") if fees else (lambda x: "not measured")
        print(f"\n--- {name}: settled bets {len(e):,}, accounts {o['accounts']:,}, win rate "
              f"{o['win_rate']:.4f}, stake mean {o['stake_mean']:,.0f} median {o['stake_median']:,.1f} dollars")
        print(f"    every settled bet of the class: {ab['bets']:,} bets, {ab['staked']:,.0f} dollars "
              f"staked, return on stake {100 * ab['return_on_stake']:+.2f}%, fee {feetxt(ab['fee_on_stake'])}")
        print(f"    later settled bets in 7 days after a loss: {lt['bets_after_a_loss']:.2f} bets, "
              f"{lt['staked_after_a_loss']:,.0f} dollars; they are {100 * lt['share_of_all_later_bets']:.1f}% "
              f"of all later bets; return on stake {100 * lt['return_on_stake']:+.2f}% "
              f"(after a win {100 * lt['return_on_stake_after_a_win']:+.2f}%, after a loss "
              f"{100 * lt['return_on_stake_after_a_loss']:+.2f}%), fee {feetxt(lt['fee_on_stake'])}"
              + (f"; staked in fee-charging markets {100 * lt['share_staked_in_fee_markets']:.1f}%"
                 if fee_mk else ""))
        for lab, v in o["effect"].items():
            dg = 3 if "log" in lab or "number" in lab else 2
            print(f"    {lab:36s} " + " | ".join(
                f"{k.replace('_', ' ')} {_ci(b_, s_, scale=1.0, digits=dg)}" for k, (b_, s_) in v.items()),
                flush=True)
        print(f"    extra stake after a win ({ds:+,.0f} dollars) times the return on stake of the later "
              f"bets: {o['implied']['times_return_before_fee']:+.2f} dollars before the fee, "
              f"{o['implied']['times_return_after_fee']:+.2f} after")
    res = _clean(res)
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1)
    return res


# ----------------------------------------------------------------------------------------------- the rounds
def round_tests(bets_glob, out_json) -> dict:
    """Bets against the last result and bets with it: return per share and as a share of the price paid, and
    the return of an account's round bets against its own share of bets with the last result."""
    con = connect(memory_limit="3GB", threads=6)
    b = con.sql(f"SELECT wid, clsc, rnd, streak, up, side, c_tok "
                f"FROM read_parquet('{sql_path(bets_glob)}')").df()
    con.close()
    f4 = np.float32
    b["W"] = np.where(b.side > 0, b.up, 1 - b.up).astype(f4)
    b["ret"] = (b.W - b.c_tok).astype(f4)                  # as in `rounds.tests`
    b["against"] = (np.sign(b.streak) != b.side).astype(f4)
    paid = np.round(b.c_tok.to_numpy(np.float64), AMOUNT_DECIMALS)
    b["rr"] = np.where((paid >= BAND[0]) & (paid <= BAND[1]),
                       (b.W.to_numpy(np.float64) - paid) / paid, np.nan)
    res = {"bets": len(b), "classes": {}}
    print(f"round bets {len(b):,}; accounts {b.wid.nunique():,}")
    for ci, name in enumerate(CLASS_NAMES[:3]):
        d = b[b.clsc == ci]
        if len(d) < MIN_ROWS:
            continue
        rnd, wid = d.rnd.to_numpy(), d.wid.to_numpy()
        x = d[["against"]].to_numpy(float)
        r = fe_ols(d.ret.to_numpy(), x, cl=rnd, cl2=wid, names=["x"])
        rp = fe_ols(d.rr.to_numpy(), x, cl=rnd, cl2=wid, names=["x"])
        m, ms, _ = mean_se(d.ret.to_numpy(float), cl=rnd, cl2=wid)
        mp, mps, _ = mean_se(d.rr.to_numpy(float), cl=rnd, cl2=wid)
        o = {"bets": len(d), "accounts": int(d.wid.nunique()), "price": float(d.c_tok.mean()),
             "share_with": float(1 - d.against.mean()),
             "against_minus_with": [r["coef"]["x"], r["se"]["x"]],
             "against_minus_with_percent": [rp["coef"]["x"], rp["se"]["x"]],
             "mean_return": [m, ms], "mean_return_percent": [mp, mps]}
        print(f"\n--- {name}: bets {len(d):,}, mean price paid {o['price']:.3f}, with the last result "
              f"{o['share_with']:.4f}")
        print(f"    against minus with the last result: {_ci(*o['against_minus_with'])} cents per share, "
              f"{_ci(*o['against_minus_with_percent'])} percent of the price paid; mean return "
              f"{_ci(m, ms)} cents, {_ci(mp, mps)} percent")
        a = d.assign(wth=1 - d.against).groupby("wid").agg(share=("wth", "mean"), n=("wth", "size"),
                                                           ret=("ret", "mean"))
        a = a[a.n >= MIN_ROUND_BETS]
        o["own_measure"] = {"accounts": len(a)}
        if len(a) >= MIN_ACCOUNTS:
            third = _thirds(a.share)
            rho = spearmanr(a.share, a.ret)
            dd = d[d.wid.isin(a.index)]
            sh = a.share.reindex(dd.wid).to_numpy(float)
            rs = fe_ols(dd.ret.to_numpy(), sh[:, None], cl=dd.rnd.to_numpy(), cl2=dd.wid.to_numpy(),
                        names=["s"])
            o["own_measure"].update(
                rank_correlation=[float(rho.statistic), float(rho.pvalue)],
                return_per_10_points=[rs["coef"]["s"] * 0.1, rs["se"]["s"] * 0.1, rs["n"]], thirds={})
            print(f"    accounts with at least {MIN_ROUND_BETS} round bets: {len(a):,}; return per share "
                  f"per 10 points of the account's share of bets with the last result "
                  f"{_ci(*o['own_measure']['return_per_10_points'][:2])} cents; rank correlation "
                  f"{rho.statistic:+.3f} (p={rho.pvalue:.3g})")
            tw = third.reindex(dd.wid).to_numpy()
            for t, nm in enumerate(("lowest third", "middle third", "highest third")):
                e = dd[tw == t]
                mt, st, nt = mean_se(e.ret.to_numpy(float), cl=e.rnd.to_numpy(), cl2=e.wid.to_numpy())
                o["own_measure"]["thirds"][nm] = {"accounts": int((third == t).sum()),
                                                  "share_with": float(a.share[third == t].mean()),
                                                  "return": [mt, st, nt]}
                print(f"    {nm:14s} accounts {int((third == t).sum()):,} share with the last result "
                      f"{a.share[third == t].mean():.3f} | return per share {_ci(mt, st)} cents "
                      f"(bets {nt:,})")
        res["classes"][name] = o
    res = _clean(res)
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1)
    return res
