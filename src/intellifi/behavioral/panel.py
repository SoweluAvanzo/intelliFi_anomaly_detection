"""Selling positions in gain and adding to positions in loss: the daily decision panel and its tests.

`build` writes one row per (account, day, market) such that

  * the account sent at least one order of its own in any market that day, so it was looking;
  * it held at least one share in the market at the start of the day;
  * the market's last price before that day was between 0.05 and 0.95 and at most `MAX_STALE_DAYS` old,
    so the market was still undecided.

The state (quantity, entry price) is as of the start of the day; the outcomes are what the account did to
that position during the day. At most `DAY_CAP` days per account are kept, chosen by a hash of the address
and the day, which bounds the weight of very active accounts and is the same on every run.

`tests` compares positions in gain with positions in loss in two ways. Within account and day: among the
positions the account held that day, with errors clustered by account. Within market, day and side: among
the accounts holding the same side of the same market that day, which differ only in their entry price,
with errors clustered by account and by market. A position is in gain when the previous day's last price is
above the entry price for the side held. `twoway` absorbs the account and the market-day-side at once.

Limits of the first record that the callers switch on through `gap_mk` and `fee_mk`: share counts are
overstated in markets that charged a fee, and positions in markets that traded on both sides of the absent
day may be misstated from that day on (see `records`).
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import binomtest

from . import AMOUNT_DECIMALS, CLASS_NAMES, PAYOFF1_SQL, PRICE_DECIMALS, connect, sql_path
from .estimators import boot_ratio_diff, fe_ols, fmt, twfe
from .records import GAP_DAY, GAP_T0, GAP_T1

DAY_CAP = 200                  # days kept per account
MAX_STALE_DAYS = 14            # oldest acceptable last price before the day
N_BUCKETS = 16                 # the join of days and positions is done in this many parts
GAIN_EDGES = [-1, -0.30, -0.20, -0.10, -0.05, -0.02, 0, 0.02, 0.05, 0.10, 0.20, 0.30, 1]
MIN_ROWS, MIN_ROWS_AFTER = 200, 300   # fewest rows for which an estimate is reported
CL = list(CLASS_NAMES)


def band_sql(column: str, lo, hi) -> str:
    """SQL condition for a price inside [lo, hi], compared after rounding (see `PRICE_DECIMALS`)."""
    return f"round({column}, {PRICE_DECIMALS}) BETWEEN {lo} AND {hi}"


def build(class_dir, market_dir, acct, out=None, memory_limit="3500MB", threads=4) -> tuple:
    """Decision panel of one group of accounts.

    Reads `rows.parquet` and `eod.parquet` in `class_dir`, `mk.parquet` and `px.parquet` in `market_dir`,
    and the account table `acct`; writes `out` (default `class_dir`/panel.parquet)."""
    d, m = sql_path(class_dir), sql_path(market_dir)
    out = out or f"{class_dir}/panel.parquet"
    db = Path(class_dir) / "w5.db"
    c = connect(db, memory_limit=memory_limit, threads=threads, keep_order=False,
                temp_directory=f"{class_dir}/_spill5", max_temp_gb=40)
    t = time.time()

    def log(*a):
        print(*a, round(time.time() - t), "s", flush=True)

    c.execute(f"""CREATE OR REPLACE TABLE mkd AS SELECT cid, (t_last//86400)::INT d_end, category,
      {PAYOFF1_SQL} payoff1 FROM '{m}/mk.parquet'""")
    c.execute(f"CREATE OR REPLACE TABLE acct AS SELECT wallet, wid FROM '{sql_path(acct)}' WHERE main")
    # the days on which the account sent an order of its own, at most DAY_CAP of them
    c.execute(f"""CREATE OR REPLACE TABLE ad AS SELECT wallet, d FROM (
      SELECT wallet, d,
             row_number() OVER (PARTITION BY wallet ORDER BY hash(wallet || '|' || d::VARCHAR)) rk
      FROM (SELECT DISTINCT wallet, (ts//86400)::INT d FROM '{d}/rows.parquet' WHERE rl='T'))
      WHERE rk<={DAY_CAP}""")
    # the state after the last trade of day d holds at the start of the days d+1 .. next trading day
    c.execute(f"""CREATE OR REPLACE TABLE iv AS SELECT * FROM (
      SELECT e.wallet, e.cid, e.d+1 d_lo,
             coalesce(lead(e.d) OVER (PARTITION BY e.wallet, e.cid ORDER BY e.d), m.d_end) d_hi,
             e.q, e.avgc, e.side, e.ep, e.t_open
      FROM '{d}/eod.parquet' e JOIN mkd m USING(cid))
      WHERE abs(round(q, {AMOUNT_DECIMALS}))>=1 AND d_hi>=d_lo""")
    c.execute(f"""CREATE OR REPLACE TABLE ev AS SELECT wallet, cid, (ts//86400)::INT d, ep,
      max((typ='R' AND rl='T')::INT) sold_tk, max((typ='R' AND rl='M')::INT) sold_mk,
      max((typ='A' AND rl='T')::INT) add_tk, max((typ='A' AND rl='M')::INT) add_mk,
      sum(CASE WHEN typ='R' AND rl='T' THEN qty*pe END)
        /sum(CASE WHEN typ='R' AND rl='T' THEN qty END) sell_pe,
      sum(CASE WHEN typ='A' AND rl='T' THEN qty*pe END)
        /sum(CASE WHEN typ='A' AND rl='T' THEN qty END) add_pe
      FROM '{d}/rows.parquet' GROUP BY 1,2,3,4""")
    log("ad, iv, ev", c.sql("SELECT (SELECT count(*) FROM ad), (SELECT count(*) FROM iv), "
                            "(SELECT count(*) FROM ev)").fetchone())
    c.execute("""CREATE OR REPLACE TABLE pn (wid INTEGER, d INTEGER, cid VARCHAR, q DOUBLE,
      avgc DOUBLE, side INTEGER, age INTEGER, p_prev DOUBLE, p_close DOUBLE, sold_tk TINYINT,
      sold_mk TINYINT, add_tk TINYINT, add_mk TINYINT, sell_pe DOUBLE, add_pe DOUBLE,
      payoff1 TINYINT, d_end INTEGER)""")
    for b in range(N_BUCKETS):
        c.execute(f"""INSERT INTO pn
        WITH j AS (SELECT a.wallet, a.d, i.cid, i.q, i.avgc, i.side, i.ep, i.t_open
                   FROM ad a JOIN iv i ON a.wallet=i.wallet AND a.d BETWEEN i.d_lo AND i.d_hi
                   WHERE hash(a.wallet || 'b')%{N_BUCKETS}={b}),
        j1 AS (SELECT j.*, px.p p_prev, px.d d_prev
               FROM j ASOF JOIN '{m}/px.parquet' px ON j.cid=px.cid AND j.d>px.d),
        jp AS (SELECT j1.*, pc.p p_close
               FROM j1 ASOF JOIN '{m}/px.parquet' pc ON j1.cid=pc.cid AND j1.d>=pc.d)
        SELECT w.wid, jp.d, jp.cid, jp.q, jp.avgc, jp.side, (jp.d - jp.t_open//86400)::INT,
               jp.p_prev, jp.p_close, coalesce(e.sold_tk,0), coalesce(e.sold_mk,0),
               coalesce(e.add_tk,0), coalesce(e.add_mk,0), e.sell_pe, e.add_pe, m.payoff1, m.d_end
        FROM jp JOIN acct w USING(wallet) JOIN mkd m USING(cid)
        LEFT JOIN ev e ON e.wallet=jp.wallet AND e.cid=jp.cid AND e.d=jp.d AND e.ep=jp.ep
        WHERE {band_sql('jp.p_prev', 0.05, 0.95)}
          AND jp.d - jp.d_prev <= {MAX_STALE_DAYS}""")
        log("bucket", b, c.sql("SELECT count(*) FROM pn").fetchone())
    c.execute(f"COPY (SELECT * FROM pn ORDER BY wid, d, cid) TO '{sql_path(out)}' (FORMAT PARQUET)")
    res = c.sql("SELECT count(*), count(DISTINCT wid), count(DISTINCT cid), sum(sold_tk), "
                "sum(add_tk) FROM pn").fetchone()
    log("panel", res)
    c.close()
    for p in (db, Path(str(db) + ".wal")):
        if p.exists():
            p.unlink()
    return res


def exclusion_sql(gap_mk=None, fee_mk=None) -> str:
    """Conditions on panel rows `p` that leave out what the first record cannot measure.

    gap_mk: market table; position-days from the absent day on, in markets that traded on both sides of it.
    fee_mk: table of `records.v1_fee_markets`; every position-day in a market that charged a fee."""
    s = ""
    if gap_mk:
        s += (f" AND NOT (p.d >= {GAP_DAY} AND p.cid IN (SELECT cid FROM '{sql_path(gap_mk)}' "
              f"WHERE t_first < {GAP_T0} AND t_last >= {GAP_T1}))")
    if fee_mk:
        s += f" AND p.cid NOT IN (SELECT cid FROM '{sql_path(fee_mk)}' WHERE n_fee > 0)"
    return s


def _clean(o):
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items() if k != "V"}
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def load(panel_glob, acct_glob, mkid, lo=0.10, hi=0.90, gap_mk=None, fee_mk=None, certain=None,
         memory_limit="4GB", threads=6, extra=()) -> pd.DataFrame:
    """Panel rows with the previous close in [lo, hi] and a position not exactly at break-even, with the
    regressors of the tests. With `certain` (parquet of account ids) only the listed accounts stay
    "automated"; the other automated accounts are moved to "unclassified". `extra` names columns to keep
    among those the tests of this module do not use: q, age, d_end, add_pe."""
    auto = (f"(CASE WHEN p.wid IN (SELECT wid FROM '{sql_path(certain)}') THEN 1 ELSE 3 END)"
            if certain else "1")
    con = connect(memory_limit=memory_limit, threads=threads)
    p = con.sql(f"""SELECT p.wid, p.d, m.mid, p.q, p.avgc, p.side::TINYINT side, p.age, p.p_prev,
               p.p_close, p.sold_tk, p.sold_mk, p.add_tk, p.add_mk, p.sell_pe::FLOAT sell_pe,
               p.add_pe::FLOAT add_pe, p.payoff1, p.d_end,
               (CASE a.cls WHEN 'human' THEN 0 WHEN 'automated' THEN {auto}
                           WHEN 'occasional' THEN 2 ELSE 3 END)::TINYINT clsc
        FROM read_parquet('{sql_path(panel_glob)}') p
        JOIN (SELECT wid, cls FROM read_parquet('{sql_path(acct_glob)}')) a USING(wid)
        JOIN '{sql_path(mkid)}' m USING(cid)
        WHERE {band_sql('p_prev', lo, hi)}
          AND abs(side*(p_prev-avgc)) > 1e-9
        {exclusion_sql(gap_mk, fee_mk)}""").df()
    con.close()
    p["cls"] = pd.Categorical.from_codes(p.clsc.to_numpy(), CL)
    # paper gain per share, in price units; rounded, so that a gain of exactly 0.02 is not 0.0200000000000002
    p["g"] = np.round(p.side * (p.p_prev - p.avgc), PRICE_DECIMALS)
    p["gain"] = (p.g > 0).astype(float)
    p["loss"] = 1.0 - p.gain
    p["ptok"] = np.where(p.side > 0, p.p_prev, 1 - p.p_prev)
    p["lval"] = np.log(np.abs(p.q) * p.ptok)
    p["lage"] = np.log1p(p.age.clip(lower=0))
    p["sold_any"] = ((p.sold_tk + p.sold_mk) > 0).astype(float)
    p["add_any"] = ((p.add_tk + p.add_mk) > 0).astype(float)
    p["cidc"] = p.mid
    p["ad"] = pd.factorize(p.wid.to_numpy(np.int64) * 100000 + p.d.to_numpy(np.int64))[0]
    p["mds"] = pd.factorize((p.mid.to_numpy(np.int64) * 100000 + p.d.to_numpy(np.int64)) * 2
                            + (p.side.to_numpy() > 0))[0]
    p["tte"] = np.log1p((p.d_end - p.d).clip(lower=0))
    return p.drop(columns=[c for c in ("q", "age", "d_end", "add_pe", "mid", "clsc") if c not in extra])


def _block(p, res, title, y, x, key):
    """One outcome `y` on one status `x`, class by class, and the difference between hand-operated and
    automated accounts from one pooled regression with class-specific cells and controls."""
    print(f"\n== {title} ==")
    out = {}
    for c in CL:
        d = p[p.cls == c]
        if len(d) < MIN_ROWS:
            continue
        o = {}
        # within account-day: among the positions the account held that day
        r = fe_ols(d[y], d[[x]].to_numpy(), fe=d.ad, cl=d.wid, names=[x])
        o["acct_day"] = r
        ctrl = [x, "lval", "lage", "tte", "ptok"]
        r2 = fe_ols(d[y], d[ctrl].to_numpy(), fe=d.ad, cl=d.wid, names=ctrl)
        o["acct_day_ctrl"] = r2
        # within market-day-side: among accounts holding the same side of the same market that day;
        # those cells lie inside the market clusters
        mdsx = [x, "lval", "lage"]
        r3 = fe_ols(d[y], d[mdsx].to_numpy(), fe=d.mds, cl=d.wid, cl2=d.cidc, names=mdsx)
        o["mkt_day_side"] = r3
        print(f"{c:13s} mean {d[y].mean():.4f} | account-day {fmt(r, x)} n={r['n']:,} "
              f"accts={r['clusters']:,} | +controls {fmt(r2, x)} | "
              f"same market-day-side {fmt(r3, x)} n={r3['n']:,} cells={r3['cells']:,}")
        out[c] = {k: {"b": v["coef"][x], "se": v["se"][x], "n": v["n"], "cells": v["cells"],
                      "clusters": v["clusters"], "ymean": v["ymean"]} for k, v in o.items()}
    d = p[p.cls.isin(["human", "automated"])].copy()
    if len(d) < MIN_ROWS:
        res[key] = out
        return
    d["H"] = (d.cls == "human").astype(float)
    d["xH"] = d[x] * d.H
    for c_ in ["lval", "lage"]:
        d[c_ + "H"] = d[c_] * d.H
    ra = fe_ols(d[y], d[[x, "xH"]].to_numpy(), fe=d.ad, cl=d.wid, names=[x, "xH"])
    pooled = [x, "xH", "lval", "lage", "lvalH", "lageH"]
    rb = fe_ols(d[y], d[pooled].to_numpy(),
                fe=d.mds.to_numpy(np.int64) * 2 + d.H.to_numpy(np.int64),
                cl=d.wid, cl2=d.cidc, names=pooled)
    print(f"   pooled interaction (human x {x}): account-day {fmt(ra, 'xH')} | "
          f"same market-day-side {fmt(rb, 'xH')}")
    out["pooled_interaction"] = {"acct_day": [ra["coef"]["xH"], ra["se"]["xH"]],
                                 "mkt_day_side": [rb["coef"]["xH"], rb["se"]["xH"]]}
    if "human" in out and "automated" in out:
        for k in ["acct_day", "acct_day_ctrl", "mkt_day_side"]:
            b = out["human"][k]["b"] - out["automated"][k]["b"]
            s = (out["human"][k]["se"] ** 2 + out["automated"][k]["se"] ** 2) ** 0.5
            out.setdefault("human_minus_automated", {})[k] = {"b": b, "se": s}
            print(f"   human minus automated, {k}: {b:+.4f} [{b-1.96*s:+.4f}, {b+1.96*s:+.4f}]")
    res[key] = out


def tests(panel_glob, acct_glob, mkid, out_json, lo=0.10, hi=0.90, gap_mk=None, fee_mk=None,
          certain=None) -> dict:
    """All tests on the decision panel; prints the tables and writes `out_json`."""
    p = load(panel_glob, acct_glob, mkid, lo, hi, gap_mk, fee_mk, certain)
    res = {"band": [lo, hi], "rows": len(p)}
    print(f"panel rows {len(p):,} in band [{lo},{hi}]; accounts {p.wid.nunique():,}; "
          f"markets {p.cidc.nunique():,}")
    print(p.groupby("cls", observed=True).agg(
        rows=("wid", "size"), accounts=("wid", "nunique"), acct_days=("ad", "nunique"),
        gain_share=("gain", "mean"), sold_tk=("sold_tk", "mean"), sold_any=("sold_any", "mean"),
        add_tk=("add_tk", "mean"), add_any=("add_any", "mean")).round(4).to_string())

    _block(p, res, "H1 selling: P(sell by own order) on paper gain", "sold_tk", "gain", "sell_tk")
    _block(p, res, "H1 selling, any role (own order or resting order filled)", "sold_any", "gain",
           "sell_any")
    _block(p, res, "H2 adding: P(add by own order) on paper loss", "add_tk", "loss", "add_tk")
    _block(p, res, "H2 adding, any role", "add_any", "loss", "add_any")

    # Selling a position whose market was decided during the day (at 0.97, say) is cashing out, not a
    # choice between a position in gain and one in loss. Two versions without it: days on which the
    # market was still undecided at the close, and sales counted only when made at a price of the
    # outcome held within 0.05-0.95.
    print("\n== H1 without sales after the market was decided ==")
    # the sale price is read in single precision, so it is compared after rounding to six decimals
    p["tokpx"] = np.round(np.where(p.side > 0, p.sell_pe, 1 - p.sell_pe).astype(np.float64), AMOUNT_DECIMALS)
    p["sold_unc"] = ((p.sold_tk == 1) & (p.tokpx >= 0.05) & (p.tokpx <= 0.95)).astype(float)
    close = np.round(p.p_close.to_numpy(np.float64), PRICE_DECIMALS)
    und = (close >= 0.05) & (close <= 0.95)
    res["undecided"] = {}
    print(f"   position-days on which the market left 0.05-0.95 by the close: {1 - und.mean():.3f}; "
          f"sales by own order made outside 0.05-0.95: "
          f"{1 - p.sold_unc.sum() / max(p.sold_tk.sum(), 1):.3f}")
    for c in ["human", "automated", "occasional"]:
        for nm, d, y in [("days still undecided at the close", p[(p.cls == c).to_numpy() & und],
                          "sold_tk"),
                         ("sales priced within 0.05-0.95", p[p.cls == c], "sold_unc")]:
            if len(d) < MIN_ROWS:
                continue
            ra = fe_ols(d[y], d[["gain"]].to_numpy(), fe=d.ad, cl=d.wid, names=["gain"])
            rb = fe_ols(d[y], d[["gain", "lval", "lage"]].to_numpy(), fe=d.mds, cl=d.wid,
                        cl2=d.cidc, names=["gain", "lval", "lage"])
            print(f"{c:13s} {nm:34s} mean {d[y].mean():.4f} | account-day {fmt(ra,'gain')} "
                  f"n={ra['n']:,} | same market-day-side {fmt(rb,'gain')} n={rb['n']:,}")
            res["undecided"][f"{c}|{nm}"] = {
                "acct_day": [ra["coef"]["gain"], ra["se"]["gain"], ra["n"]],
                "mkt_day_side": [rb["coef"]["gain"], rb["se"]["gain"], rb["n"]], "ymean": ra["ymean"]}
    p = p.drop(columns=["tokpx", "sold_unc", "sell_pe"])

    # proportions of gains and of losses realised, on account-days with at least one sale by own order
    print("\n== Proportion of gains realised (PGR) and of losses realised (PLR), "
          "days with a sale by own order ==")
    ad = p.ad.to_numpy()
    sd = p[(np.bincount(ad, weights=p.sold_tk.to_numpy(float)) > 0)[ad]].copy()
    for k, col in [("RG", (sd.gain == 1) & (sd.sold_tk == 1)), ("PG", (sd.gain == 1)),
                   ("RL", (sd.gain == 0) & (sd.sold_tk == 1)), ("PL", (sd.gain == 0))]:
        sd[k] = col.astype(float)
    res["odean"] = {}
    for c in CL:
        d = sd[sd.cls == c]
        if d.PG.sum() < 50 or d.PL.sum() < 50:
            continue
        diff, lo_, hi_, pgr, plr, A = boot_ratio_diff(d, "wid", "RG", "PG", "RL", "PL")
        print(f"{c:13s} PGR {pgr:.3f}  PLR {plr:.3f}  difference {diff:+.3f} "
              f"[{lo_:+.3f}, {hi_:+.3f}]  accounts {A:,} position-days {len(d):,}")
        res["odean"][c] = {"pgr": pgr, "plr": plr, "diff": diff, "lo": lo_, "hi": hi_,
                           "accounts": A, "rows": len(d)}

    # is the difference typical of accounts or carried by a few?
    print("\n== Per-account difference PGR - PLR (accounts with at least 10 winners and 10 losers "
          "at risk on sale days) ==")
    res["per_account"] = {}
    for c in CL:
        a = sd[sd.cls == c].groupby("wid")[["RG", "PG", "RL", "PL"]].sum()
        a = a[(a.PG >= 10) & (a.PL >= 10)]
        if len(a) < 20:
            continue
        dd = a.RG / a.PG - a.RL / a.PL
        pos = int((dd > 0).sum())
        nz = int((dd != 0).sum())
        pv = float(binomtest(pos, nz, 0.5).pvalue)
        print(f"{c:13s} accounts {len(a):,}  median {dd.median():+.3f}  mean {dd.mean():+.3f}  "
              f"share above zero {pos/max(nz,1):.3f} (sign test p={pv:.3g})  "
              f"quartiles {dd.quantile(.25):+.3f} / {dd.quantile(.75):+.3f}")
        res["per_account"][c] = {"accounts": len(a), "median": float(dd.median()),
                                 "mean": float(dd.mean()), "share_pos": pos / max(nz, 1),
                                 "p_sign": pv}

    # selling rate by size of the paper gain per share (price units)
    print("\n== P(sell by own order) by paper gain per share ==")
    p["gbin"] = pd.cut(p.g, GAIN_EDGES)
    hz = p[p.cls.isin(["human", "automated"])].groupby(["cls", "gbin"], observed=True).agg(
        n=("sold_tk", "size"), sell=("sold_tk", "mean"), add=("add_tk", "mean")).round(4)
    print(hz.unstack(0).to_string())
    res["hazard"] = {f"{k[0]}|{k[1]}": v for k, v in hz.to_dict("index").items()}
    # local contrast around zero: positions within 2 cents of break-even
    print("\n== Jump at break-even: |gain| <= 0.02 per share ==")
    loc = p[np.abs(p.g) <= 0.02]
    res["jump"] = {}
    for c in ["human", "automated"]:
        d = loc[loc.cls == c]
        if len(d) < MIN_ROWS_AFTER:
            continue
        r = fe_ols(d.sold_tk, d[["gain"]].to_numpy(), fe=d.ad, cl=d.wid, names=["gain"])
        r0 = fe_ols(d.sold_tk, d[["gain"]].to_numpy(), cl=d.wid, names=["gain"])
        print(f"{c:13s} raw {fmt(r0,'gain')} n={r0['n']:,} | within account-day {fmt(r,'gain')} "
              f"n={r['n']:,}")
        res["jump"][c] = {"raw": [r0["coef"]["gain"], r0["se"]["gain"], r0["n"]],
                          "acct_day": [r["coef"]["gain"], r["se"]["gain"], r["n"]]}

    # what happened next: return per share of the position from the close of the day to the payoff
    print("\n== Return per share from the closing price of the decision day to resolution "
          "(resolved markets; days with a sale by own order) ==")
    q = sd[sd.payoff1.notna()].copy()
    q["r"] = q.side * (q.payoff1 - q.p_close)
    q["grp"] = np.where(q.gain == 1, np.where(q.sold_tk == 1, "winner sold", "winner kept"),
                        np.where(q.sold_tk == 1, "loser sold", "loser kept"))
    groups = ["winner sold", "winner kept", "loser sold", "loser kept"]
    res["after"] = {}
    for c in CL:
        d = q[q.cls == c]
        if len(d) < MIN_ROWS_AFTER:
            continue
        X = pd.get_dummies(d.grp).reindex(columns=groups, fill_value=False).astype(float)
        b = np.linalg.lstsq(X.to_numpy(), d.r.to_numpy(), rcond=None)[0]       # the four group means
        line = []
        for a_, b_ in [("winner sold", "loser kept"), ("winner sold", "winner kept"),
                       ("loser sold", "loser kept")]:
            dd = d[d.grp.isin([a_, b_])]
            if dd.grp.nunique() < 2:
                continue
            r = fe_ols(dd.r, (dd.grp == a_).astype(float).to_numpy(), cl=dd.cidc, cl2=dd.wid,
                       names=["x"])
            line.append(f"{a_} minus {b_}: {fmt(r,'x')}")
            res["after"].setdefault(c, {})[f"{a_}|{b_}"] = [r["coef"]["x"], r["se"]["x"], r["n"]]
        print(f"{c:13s} means "
              + ", ".join(f"{k} {v:+.4f} (n={int(X[k].sum()):,})" for k, v in zip(X.columns, b))
              + "\n              " + " ; ".join(line))
        res["after"].setdefault(c, {})["means"] = dict(zip(X.columns, b.tolist()))
        res["after"][c]["n"] = X.sum().astype(int).to_dict()
    res = _clean(res)
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1)
    return res


def twoway_rows(panel_glob, acct_glob, mkid, lo=0.10, hi=0.90, gap_mk=None, fee_mk=None) -> pd.DataFrame:
    """Panel rows of the hand-operated and the automated accounts for `twoway`: previous close in
    [lo, hi], position not exactly at break-even."""
    con = connect(memory_limit="4GB", threads=6)
    p = con.sql(f"""SELECT p.wid, p.d, m.mid, abs(p.q) aq, p.avgc, p.side::TINYINT side, p.age,
               p.p_prev, p.sold_tk, p.add_tk,
               (CASE a.cls WHEN 'human' THEN 0 WHEN 'automated' THEN 1 WHEN 'occasional' THEN 2
                           ELSE 3 END)::TINYINT clsc
        FROM read_parquet('{sql_path(panel_glob)}') p
        JOIN (SELECT wid, cls FROM read_parquet('{sql_path(acct_glob)}')) a USING(wid)
        JOIN '{sql_path(mkid)}' m USING(cid)
        WHERE {band_sql('p_prev', lo, hi)}
          AND abs(side*(p_prev-avgc)) > 1e-9
          AND a.cls IN ('human','automated'){exclusion_sql(gap_mk, fee_mk)}""").df()
    con.close()
    return p


def twoway(panel_glob, acct_glob, mkid, out_json, lo=0.10, hi=0.90, gap_mk=None, fee_mk=None) -> dict:
    """Selling on gain and adding on loss with the account and the market-day-side both absorbed.

    The paper gain then varies only between accounts holding the same side of the same market on the same
    day, net of each account's own average propensity to sell or to add. Hand-operated and automated
    accounts only."""
    p = twoway_rows(panel_glob, acct_glob, mkid, lo, hi, gap_mk, fee_mk)
    g = p.side * (p.p_prev - p.avgc)
    p["gain"] = (g > 0).astype(float)
    p["loss"] = 1.0 - p.gain
    p["lval"] = np.log(p.aq * np.where(p.side > 0, p.p_prev, 1 - p.p_prev))
    p["lage"] = np.log1p(p.age.clip(lower=0))
    p["mds"] = ((p.mid.to_numpy(np.int64) * 100000 + p.d.to_numpy(np.int64)) * 2
                + (p.side.to_numpy() > 0))
    res = {"band": [lo, hi]}
    for ci, cls in [(0, "human"), (1, "automated")]:
        d = p[p.clsc == ci]
        if len(d) < MIN_ROWS:
            continue
        for y, x in [("sold_tk", "gain"), ("add_tk", "loss")]:
            r = twfe(d[y].to_numpy(float), d[[x, "lval", "lage"]].to_numpy(float), d.wid.to_numpy(),
                     d.mds.to_numpy(), d.wid.to_numpy(), [x, "lval", "lage"])
            print(f"{cls:10s} {y} on {x}, account and market-day-side fixed effects: {fmt(r, x)} "
                  f"n={r['n']:,} accounts={r['accounts_fe']:,} cells={r['cells_fe']:,} "
                  f"iterations={r['iterations']}", flush=True)
            res[f"{cls}|{y}"] = {"b": r["coef"][x], "se": r["se"][x], "n": r["n"],
                                 "accounts": r["accounts_fe"], "cells": r["cells_fe"]}
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1)
    return res
