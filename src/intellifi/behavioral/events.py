"""Behaviour after a bet has won or lost: the event table and its tests.

Unit: a "bet" is the first time an account takes a position in a market. Its stake and price are those of
the purchases of the first hour of that position.

Event: a bet entered at a price of the outcome bought between `PRICE_LO` and `PRICE_HI`, in a market whose
winner is known. Treatment W: the side first taken turned out to be the winning one, whatever the account
did afterwards. Event time tau: the market's last trade at a price between 0.05 and 0.95, after which the
outcome is settled in the market's eyes. Behaviour is measured on the bets the account opens in other
markets after tau. Only events whose 30 days of follow-up lie inside the record are kept.

Identification: given the price paid, W differs from its expectation only by the outcome of the event. The
regressions control for the price paid (linear and in bins) and for the account's record on events settled
before the bet was placed (`add_past`). No account fixed effect is used: it would tie the outcome of a bet
mechanically to the outcomes of the account's other bets. Two placebo regressions put the same outcome,
measured before tau and before the bet was placed, on W; both should be zero.

The class of an account depends on how much it traded over the whole record, which a win itself increases,
so `tests` reports all accounts and all accounts that are not automated before the single classes.
"""
from __future__ import annotations

import gc
import json

import numpy as np
import pandas as pd

from . import AMOUNT_DECIMALS, CLASS_CODE_SQL, DAY, PAYOFF1_SQL, PRICE_DECIMALS, connect, sql_path
from .estimators import fmt, ols_lean

PRICE_LO, PRICE_HI = 0.15, 0.85          # price of the outcome bought, for a bet to be an event
STAKE_WINDOW = 3600                      # seconds after the opening trade that count towards the bet
FOLLOW_UP = 30 * DAY
SHIFT = 2 ** 31                          # sort key: account id * SHIFT + time (times are below 2**31)
EDGES = [0.25, 0.35, 0.45, 0.55, 0.65, 0.75]     # right-closed price bins; [0.15, 0.25] is the base
# fewest rows for which an estimate is reported: a regression, a group of accounts, a bin of the bet size
MIN_REG, MIN_GROUP, MIN_BIN = 500, 1000, 2000
# categories of a market table (column cat2) as integer codes; anything else is 0
CATEGORIES = ("Price Action", "Crypto", "Sports", "Politics", "Finance", "Other", "Sci-Tech", "Culture")
# a named up-or-down round of any length (5 minutes, 15 minutes, 4 hours)
ROUND_SLUG = r"^[a-z]+-updown-[0-9a-z]+-[0-9]+$"

OUTCOMES = [
    ("placed another bet within 30 days", "back30", None),
    ("any new bet within 1 day", "any_post1", "any_pre1"),
    ("log(1+new bets), 1 day", "ln_n1", "ln_npre1"),
    ("log(1+new bets), 7 days", "ln_n7", "ln_npre7"),
    ("price paid on the next bet", "c_next", "c_pre7"),
    ("mean price paid, next 7 days", "c_post7", "c_pre7"),
    ("share of bets priced below 0.20, next 7 days", "lng_post7", "lng_pre7"),
    ("log stake of the next bet minus this bet's", "rel_ls_next", None),
    ("mean log stake, next 7 days", "ls_post7", "ls_pre7"),
    ("next bet in the same category", "same_next", "same_pre7"),
    ("share of bets in the same category, next 7 days", "same_post7", "same_pre7"),
    ("return per share on the bets of the next 7 days", "ret_post7", None),
]
# the same quantity measured before the bet was placed, for each quantity measured before tau
ENT = {"any_pre1": "any_ent1", "ln_npre1": "ln_nent1", "ln_npre7": "ln_nent7", "c_pre7": "c_ent7",
       "lng_pre7": "lng_ent7", "ls_pre7": "ls_ent7", "same_pre7": "same_ent7"}
BASE = ["W", "c_tok"] + [f"pb{j}" for j in range(6)]
SKILL = ["past", "past1", "ln_npast"]
GROUPS = [("all accounts", "TRUE"), ("not automated", "clsc<>1"), ("human", "clsc=0"),
          ("automated", "clsc=1"), ("occasional", "clsc=2"), ("unclassified", "clsc=3")]
SAMPLES = [("excluding the short up/down rounds (5-minute, 15-minute, 4-hour)", "NOT updown"),
           ("all markets", "TRUE")]
MAX_EVENTS = 30_000_000        # a group above this size is not estimated (memory)
KEEP = ["W", "ret", "ls", "rel", "loo", "loo1", "back30", "n_post7",
        "any_post1", "any_pre1", "any_ent1", "ln_n1", "ln_npre1", "ln_nent1", "ln_n7", "ln_npre7",
        "ln_nent7", "c_next", "c_post7", "c_pre7", "c_ent7", "lng_post7", "lng_pre7", "lng_ent7",
        "rel_ls_next", "ls_post7", "ls_pre7", "ls_ent7", "same_next", "same_post7", "same_pre7",
        "same_ent7", "ret_post7"]


def _category_sql() -> str:
    whens = " ".join(f"WHEN '{c}' THEN {i + 1}" for i, c in enumerate(CATEGORIES))
    return f"(CASE cat2 {whens} ELSE 0 END)::TINYINT"


def build(class_dir, market_dir, acct, out, mkid, t_end=None, memory_limit="3GB", threads=4) -> dict:
    """Event table of one group of accounts.

    Reads `rows.parquet` in `class_dir`, `mk.parquet` in `market_dir`, the account table `acct` and the
    table of integer market ids `mkid`. `t_end` is the time of the last fill of the record (default: the
    latest bet of the group, which understates it); events settled less than 30 days before it are
    dropped. A market without a name cannot be a named round and counts as an ordinary market."""
    d, m = sql_path(class_dir), sql_path(market_dir)
    con = connect(memory_limit=memory_limit, threads=threads, temp_directory=f"{class_dir}/_spill6")
    e = con.sql(f"""
    WITH ent AS (SELECT wallet, cid, min(t_open) t0, any_value(side)::INT side,
        sum(qty * CASE WHEN side>0 THEN pe ELSE 1-pe END) stake,
        round(sum(qty * CASE WHEN side>0 THEN pe ELSE 1-pe END)/sum(qty), {PRICE_DECIMALS}) c_tok
      FROM '{d}/rows.parquet'
      WHERE ep=1 AND typ IN ('O','A') AND ts <= t_open + {STAKE_WINDOW} GROUP BY 1,2),
     m AS (SELECT cid, t_unc, t_first, t_last, {_category_sql()} cat,
        coalesce(regexp_matches(slug,'{ROUND_SLUG}'), FALSE) updown,
        {PAYOFF1_SQL} payoff1 FROM '{m}/mk.parquet')
    SELECT a.wid, {CLASS_CODE_SQL} clsc, i.mid, ent.t0, ent.side, ent.stake, ent.c_tok, m.t_unc,
           m.cat, m.updown, m.payoff1
    FROM ent JOIN '{sql_path(acct)}' a USING(wallet) JOIN m USING(cid)
    JOIN '{sql_path(mkid)}' i USING(cid)
    WHERE a.main AND ent.stake > 0 ORDER BY a.wid, ent.t0, ent.cid""").df()
    con.close()
    if len(e) == 0:
        raise ValueError(f"no bet found for the accounts of {class_dir}: the group is empty, or one of its "
                         "tables (rows, account table, market table, market ids) does not match the others")
    e["W"] = np.where(e.payoff1.isna(), np.nan, np.where(e.side > 0, e.payoff1, 1 - e.payoff1))
    e["ret"] = e.W - e.c_tok                              # surprise: won minus price paid
    e["ls"] = np.log(e.stake)
    e["lng"] = (e.c_tok < 0.2).astype(float)
    e["cat"] = e.cat.astype(int)
    e["cidc"] = e.mid.astype(np.int32)
    T_END = int(t_end) if t_end is not None else int(e.t0.max())
    print(f"bets {len(e):,}; accounts {e.wid.nunique():,}; data end {T_END}")
    wid, t0 = e.wid.to_numpy(np.int64), e.t0.to_numpy(np.int64)
    key = wid * SHIFT + t0
    assert (np.diff(key) >= 0).all()

    def cs(x):
        return np.concatenate([[0.0], np.cumsum(np.nan_to_num(x.to_numpy(float)))])

    C = {"n": cs(pd.Series(np.ones(len(e)))), "c": cs(e.c_tok), "ls": cs(e.ls), "lng": cs(e.lng),
         "ret": cs(e.ret), "retn": cs(e.ret.notna().astype(float)), "ud": cs(e.updown.astype(float))}
    # a second ordering, by account, category and time, for the counts of bets in the same category
    ncat = int(e.cat.max()) + 1
    key2 = (wid * ncat + e.cat.to_numpy(np.int64)) * SHIFT + t0
    key2s = key2[np.argsort(key2, kind="stable")]
    ev = e[(e.c_tok >= PRICE_LO) & (e.c_tok <= PRICE_HI) & e.W.notna() & e.t_unc.notna()
           & (e.t0 <= e.t_unc)].copy()
    ev["tau"] = ev.t_unc.astype(np.int64)
    ev["idx"] = ev.index.to_numpy()
    res = {"bets": len(e), "events_all": len(ev)}

    def window(lo, hi, name):
        """Sums over the account's bets with lo < t0 <= hi, the event's own bet excluded."""
        w = ev.wid.to_numpy(np.int64)
        i_lo = np.searchsorted(key, w * SHIFT + lo, "right")
        i_hi = np.searchsorted(key, w * SHIFT + hi, "right")
        own = ((ev.t0.to_numpy() > lo) & (ev.t0.to_numpy() <= hi)).astype(float)
        ix = ev.idx.to_numpy()
        ownv = {"n": 1.0, "c": e.c_tok.to_numpy()[ix], "ls": e.ls.to_numpy()[ix],
                "lng": e.lng.to_numpy()[ix], "ret": np.nan_to_num(e.ret.to_numpy()[ix]),
                "retn": e.ret.notna().to_numpy(float)[ix], "ud": e.updown.to_numpy(float)[ix]}
        out = {k: arr[i_hi] - arr[i_lo] - own * ownv[k] for k, arr in C.items()}
        k2 = (w * ncat + ev.cat.to_numpy(np.int64)) * SHIFT
        same = (np.searchsorted(key2s, k2 + hi, "right") - np.searchsorted(key2s, k2 + lo, "right")
                - own)
        n = out["n"]
        pos = n > 0
        f4 = np.float32
        ev[f"n_{name}"] = n.astype(f4)
        ev[f"any_{name}"] = pos.astype(f4)
        with np.errstate(invalid="ignore", divide="ignore"):
            ev[f"c_{name}"] = np.where(pos, out["c"] / n, np.nan).astype(f4)
            ev[f"ls_{name}"] = np.where(pos, out["ls"] / n, np.nan).astype(f4)
            ev[f"lng_{name}"] = np.where(pos, out["lng"] / n, np.nan).astype(f4)
            ev[f"same_{name}"] = np.where(pos, same / n, np.nan).astype(f4)
            ev[f"ret_{name}"] = np.where(out["retn"] > 0, out["ret"] / out["retn"],
                                         np.nan).astype(f4)

    tau = ev.tau.to_numpy()
    window(tau, tau + 7 * DAY, "post7")
    window(tau - 7 * DAY, tau, "pre7")
    window(tau, tau + DAY, "post1")
    window(tau - DAY, tau, "pre1")
    t0e = ev.t0.to_numpy(np.int64)
    window(t0e - 7 * DAY, t0e, "ent7")
    window(t0e - DAY, t0e, "ent1")
    # the very next bet after tau
    w = ev.wid.to_numpy(np.int64)
    i1 = np.searchsorted(key, w * SHIFT + tau, "right")
    ok = (i1 < len(e))
    ok[ok] &= (wid[i1[ok]] == w[ok])
    for col, src in [("c_next", e.c_tok.to_numpy()), ("ls_next", e.ls.to_numpy()),
                     ("t_next", t0.astype(float)), ("cat_next", e.cat.to_numpy(float))]:
        v = np.full(len(ev), np.nan)
        v[ok] = src[i1[ok]]
        ev[col] = v
    ev["gap_next"] = ev.t_next - ev.tau
    ev["same_next"] = np.where(ev.cat_next.notna(), (ev.cat_next == ev.cat).astype(float), np.nan)
    ev.loc[ev.gap_next > FOLLOW_UP, ["c_next", "ls_next", "same_next"]] = np.nan
    ev["back30"] = (ev.gap_next <= FOLLOW_UP).astype(float)      # placed another bet within 30 days
    ev = ev[ev.tau + FOLLOW_UP <= T_END].copy()                  # full follow-up observed
    ev["rel_ls7"] = ev.ls_post7 - ev.ls
    ev["rel_ls_next"] = ev.ls_next - ev.ls
    ev["ln_n7"] = np.log1p(ev.n_post7)
    ev["ln_n1"] = np.log1p(ev.n_post1)
    ev["ln_npre7"] = np.log1p(ev.n_pre7)
    ev["ln_npre1"] = np.log1p(ev.n_pre1)
    print(f"events {len(ev):,}; accounts {ev.wid.nunique():,}; markets {ev.cidc.nunique():,}")
    print(ev.groupby("clsc").agg(
        events=("W", "size"), accounts=("wid", "nunique"), win_rate=("W", "mean"),
        mean_price=("c_tok", "mean"), updown_share=("updown", "mean"), back30=("back30", "mean"),
        n_post7_med=("n_post7", "median")).round(4).to_string())
    res["events"] = len(ev)
    # Leave-one-out record of the account on its other events, and stake relative to its median stake.
    # Both use the account's later bets as well; the tests use the controls of `add_past` instead.
    g = ev.groupby("wid")
    sm = g.ret.transform("sum")
    nn = g.ret.transform("size")
    ev["loo"] = np.where(nn > 1, (sm - ev.ret) / (nn - 1).clip(lower=1), 0.0)
    ev["loo1"] = (nn > 1).astype(float)
    ev["rel"] = ev.ls - ev.groupby("wid").ls.transform("median")
    ev["ln_nent7"] = np.log1p(ev.n_ent7)
    ev["ln_nent1"] = np.log1p(ev.n_ent1)
    out_df = pd.DataFrame({
        "wid": ev.wid.to_numpy(np.int32), "clsc": ev.clsc.to_numpy(np.int8),
        "mid": ev.cidc.to_numpy(np.int32), "updown": ev.updown.to_numpy(bool),
        "t0": ev.t0.to_numpy(np.int64), "c_tok": ev.c_tok.to_numpy(np.float64)})
    for c_ in KEEP:
        out_df[c_] = ev[c_].to_numpy(np.float32)
    out_df.to_parquet(out)
    print("written", len(out_df), "columns", len(out_df.columns))
    return res


def add_past(ev_path, mk, mkid, out) -> dict:
    """Add to an event table the controls that use only what was known when the bet was placed.

      past, past1, ln_npast  mean surprise (won minus price paid), presence and log count of the
                             account's earlier events that were settled before this bet was placed
      rel_past               log stake of this bet minus the mean log stake of the account's events
                             placed before it
      first                  the account's first event
      tau                    settlement time: the market's last trade at an uncertain price"""
    con = connect(memory_limit="3GB", threads=4)
    n0 = con.sql(f"SELECT count(*) FROM '{sql_path(ev_path)}'").fetchone()[0]
    ev = con.sql(f"""SELECT e.*, m.t_unc::BIGINT tau FROM '{sql_path(ev_path)}' e
                    JOIN '{sql_path(mkid)}' i USING(mid) JOIN '{sql_path(mk)}' m USING(cid)
                    ORDER BY e.wid, e.t0, e.mid""").df()
    con.close()
    assert len(ev) == n0 and ev.tau.notna().all() and (ev.tau >= ev.t0).all()
    wid = ev.wid.to_numpy(np.int64)
    t0 = ev.t0.to_numpy(np.int64)
    tau = ev.tau.to_numpy(np.int64)
    ret = ev.ret.to_numpy(np.float64)
    ls = ev.ls.to_numpy(np.float64)
    assert np.isfinite(ret).all() and np.isfinite(ls).all()
    # events of the same account with tau < t0: settled before this bet was placed
    o = np.argsort(wid * SHIFT + tau, kind="stable")
    ks = (wid * SHIFT + tau)[o]
    cr = np.concatenate([[0.0], np.cumsum(ret[o])])
    lo = np.searchsorted(ks, wid * SHIFT, "left")
    hi = np.searchsorted(ks, wid * SHIFT + t0, "left")
    n = (hi - lo).astype(float)
    ev["past"] = np.where(n > 0, (cr[hi] - cr[lo]) / np.maximum(n, 1), 0.0).astype(np.float32)
    ev["past1"] = (n > 0).astype(np.float32)
    ev["ln_npast"] = np.log1p(n).astype(np.float32)
    # events of the same account placed before this one
    o2 = np.argsort(wid * SHIFT + t0, kind="stable")
    k2 = (wid * SHIFT + t0)[o2]
    cl = np.concatenate([[0.0], np.cumsum(ls[o2])])
    lo2 = np.searchsorted(k2, wid * SHIFT, "left")
    hi2 = np.searchsorted(k2, wid * SHIFT + t0, "left")
    n2 = (hi2 - lo2).astype(float)
    ev["rel_past"] = np.where(n2 > 0, ls - (cl[hi2] - cl[lo2]) / np.maximum(n2, 1),
                              np.nan).astype(np.float32)
    ev["first"] = (n2 == 0)
    ev.to_parquet(out)
    res = {"events": len(ev), "with_a_settled_earlier_event": float((n > 0).mean()),
           "first_events": float((n2 == 0).mean())}
    print(f"{out}: events {len(ev):,}; with a settled earlier event "
          f"{res['with_a_settled_earlier_event']:.3f}; first events {res['first_events']:.3f}")
    return res


def _price_bins(c):
    b = np.searchsorted(EDGES, np.round(c, PRICE_DECIMALS), "left")
    return [(b == j + 1).astype(np.float64) for j in range(6)]


STAKE_BINS = ("small bet (at most half the stake of its earlier bets)", "usual bet",
              "large bet (over twice the stake of its earlier bets)")


def stake_bins(rel_past) -> list:
    """Masks of the three bins of `STAKE_BINS` for the log ratio of a stake to the account's earlier stakes.
    The ratio is stored in single precision: both sides are rounded, so that a bet of exactly half or
    exactly twice the earlier stakes falls in the bin that ends there. A missing ratio is in no bin."""
    rel = np.round(np.asarray(rel_past, dtype=np.float64), AMOUNT_DECIMALS)
    half, twice = round(float(np.log(0.5)), AMOUNT_DECIMALS), round(float(np.log(2)), AMOUNT_DECIMALS)
    return [rel <= half, (rel > half) & (rel <= twice), rel > twice]


def tests(ev_glob, out_json, certain=None, only=None, all_markets=False) -> dict:
    """After a win against after a loss, on the event tables matched by `ev_glob`.

    Each outcome is estimated in levels after tau ("after"), as the change from the same window before tau
    ("change"), and twice as a placebo: the window before tau and the window before the bet was placed.
    certain: parquet of account ids; the automated accounts are then split into those listed and the rest,
    and only those two groups are estimated. only: names of the groups to estimate. all_markets: also
    estimate on the sample that includes the short rounds."""
    con = connect(memory_limit="3GB", threads=6)
    src = f"read_parquet('{sql_path(ev_glob)}')"

    def fetch(cols, where):
        a = con.sql(f"SELECT {', '.join(dict.fromkeys(cols))} FROM {src} WHERE {where}").fetchnumpy()
        return {k: (v.filled(np.nan) if isinstance(v, np.ma.MaskedArray) else v)
                for k, v in a.items()}

    def reg(A, y, extra, mask):
        """y on W, the price, the price bins and the columns of `extra`, rows of `mask` with y present"""
        m = mask & np.isfinite(y)
        if m.sum() < MIN_REG:
            return None
        c = A["c_tok"][m]
        cols = [A["W"][m].astype(np.float64), c] + _price_bins(c)
        for v in extra.values():
            cols.append(np.asarray(v[m], np.float64))
        X = np.column_stack(cols)
        # an event is one account in one market, so every (account, market) pair occurs once
        return ols_lean(y[m], X, A["wid"][m], A["mid"][m], names=BASE + list(extra),
                        pair_unique=True)

    def three(A, y, pre, mask):
        Y = A[y].astype(np.float64)
        lev = {k: A[k] for k in SKILL}
        a = b = c = e_ = None
        if pre is None:
            a = reg(A, Y, lev, mask)
        else:
            P = A[pre].astype(np.float64)
            has = np.isfinite(P).astype(np.float64)
            cv = np.nan_to_num(P)
            a = reg(A, Y, {**lev, "has": has, "cv": cv}, mask)
            b = reg(A, Y - P, {}, mask)
            c = reg(A, P, lev, mask)
            if pre in ENT:
                e_ = reg(A, A[ENT[pre]].astype(np.float64), lev, mask)
        return a, b, c, e_

    def f3(r):
        return fmt(r, "W") if r is not None else "n/a"

    def pk(r):
        return [r["coef"]["W"], r["se"]["W"]] if r else None

    groups = GROUPS
    if certain:
        s = sql_path(certain)
        groups = [("automated, certain", f"clsc=1 AND wid IN (SELECT wid FROM '{s}')"),
                  ("automated, other", f"clsc=1 AND wid NOT IN (SELECT wid FROM '{s}')")]
    if only:
        unknown = sorted(set(only) - {g[0] for g in groups})
        if unknown:
            raise ValueError(f"unknown groups of accounts {unknown}; known: {[g[0] for g in groups]}")
        groups = [g for g in groups if g[0] in only]
    samples = SAMPLES if all_markets else SAMPLES[:1]
    res = {}
    print("events", con.sql(f"SELECT count(*), count(DISTINCT wid), count(DISTINCT mid) FROM {src}"
                            ).fetchone())
    for label, flt in samples:
        n_s = con.sql(f"SELECT count(*) FROM {src} WHERE {flt}").fetchone()[0]
        print(f"\n######## {label}: events {n_s:,}", flush=True)
        res[label] = {}
        for cls, gw in groups:
            w = f"{gw} AND {flt}"
            n, na, wr, mp = con.sql(f"SELECT count(*), count(DISTINCT wid), avg(W), avg(c_tok) "
                                    f"FROM {src} WHERE {w}").fetchone()
            if n < MIN_GROUP:
                continue
            if n > MAX_EVENTS:
                print(f"--- {cls}: events {n:,} (not estimated here: too large for this machine's "
                      "memory)")
                continue
            A = fetch(["wid", "mid", "W", "c_tok"], w)
            r0 = ols_lean(A["W"], A["c_tok"].astype(np.float64)[:, None].copy(), A["wid"],
                          A["mid"], names=["c_tok"], pair_unique=True)
            print(f"--- {cls}: events {n:,}, accounts {na:,}, win rate {wr:.4f}, "
                  f"mean price {mp:.4f}, slope of winning on price {fmt(r0,'c_tok',digits=3)}",
                  flush=True)
            res[label][cls] = {"events": n, "accounts": na, "win_rate": wr, "mean_price": mp}
            for lab, y, pre in OUTCOMES:
                cols = (["wid", "mid", "W", "c_tok"] + SKILL + [y] + ([pre] if pre else [])
                        + ([ENT[pre]] if pre in ENT else []))
                A = fetch(cols, w)
                a, b, c, e_ = three(A, y, pre, np.ones(len(A["W"]), bool))
                if a is None:
                    continue
                print(f"   {lab:48s} mean {a['ymean']:+.4f} | after {f3(a)} | change {f3(b)} | "
                      f"placebo before settlement {f3(c)} | placebo before the bet {f3(e_)} | "
                      f"n={a['n']:,}", flush=True)
                res[label][cls][y] = {"mean": a["ymean"], "n": a["n"], "level": pk(a),
                                      "change": pk(b), "placebo_settle": pk(c),
                                      "placebo_entry": pk(e_)}
            # by size of the bet relative to the account's earlier stakes
            A = fetch(["wid", "mid", "W", "c_tok"] + SKILL
                      + ["rel_past", "any_post1", "any_pre1", "any_ent1", "back30"], w)
            for nm, m in zip(STAKE_BINS, stake_bins(A["rel_past"]), strict=True):
                if m.sum() < MIN_BIN:
                    continue
                a, b, c, e_ = three(A, "any_post1", "any_pre1", m)
                a2, _, _, _ = three(A, "back30", None, m)
                print(f"      {nm:40s} any new bet within 1 day: change {f3(b)}, "
                      f"placebo before the bet {f3(e_)} | another bet within 30 days {f3(a2)} | "
                      f"n={int(m.sum()):,}", flush=True)
                res[label][cls]["rel_" + nm.split(" ")[0]] = {
                    "any1_change": pk(b), "any1_placebo_entry": pk(e_), "back30": pk(a2),
                    "n": int(m.sum())}
            # the first event of each account: no earlier record to control for
            A = fetch(["wid", "mid", "W", "c_tok"] + SKILL + ["first", "back30", "any_post1"], w)
            fm = A["first"].astype(bool)
            if fm.sum() >= MIN_BIN:
                rf = reg(A, A["back30"].astype(np.float64), {}, fm)
                rf1 = reg(A, A["any_post1"].astype(np.float64), {}, fm)
                print(f"      first event of each account: another bet within 30 days {f3(rf)} | "
                      f"any new bet within 1 day {f3(rf1)} | n={int(fm.sum()):,}", flush=True)
                res[label][cls]["first_event"] = {"back30": pk(rf), "any1": pk(rf1),
                                                  "n": int(fm.sum())}
            del A
    con.close()
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1)
    return res


CLUSTER_GROUPS = [("not automated", "clsc<>1"), ("human", "clsc=0"), ("occasional", "clsc=2"),
                  ("automated", "clsc=1")]
# (label, SQL of the outcome, whether the controls for the account's earlier record enter)
CLUSTER_SPECS = [
    ("any new bet within 1 day, change", "any_post1 - any_pre1", False),
    ("any new bet within 1 day, placebo before the bet", "any_ent1", True),
    ("log(1+new bets) 7 days, change", "ln_n7 - ln_npre7", False),
    ("log(1+new bets) 7 days, placebo before the bet", "ln_nent7", True),
    ("placed another bet within 30 days", "back30", True),
    ("next bet in the same category", "same_next", True),
    ("price paid on the next bet", "c_next", True),
    ("log stake of the next bet minus this bet's", "rel_ls_next", True)]
GAP_EDGES = [3600, 6 * 3600, DAY, 3 * DAY, 7 * DAY, 30 * DAY]     # seconds from the bet to tau


def cluster_check(ev_glob, out_json, only=None) -> dict:
    """Robustness of the main after-a-win estimates, markets other than the short rounds.

    Bets settled in the same week share news, so the covariance is also clustered by account and by week
    of settlement instead of by account and market. A third estimate adds bins of the time between the
    bet and its settlement, because a bet that wins may be settled sooner after it was placed than one
    that loses, and activity fades after a bet."""
    con = connect(memory_limit="3GB", threads=6)
    res = {}
    unknown = sorted(set(only or ()) - {g[0] for g in CLUSTER_GROUPS})
    if unknown:
        raise ValueError(f"unknown groups of accounts {unknown}; known: {[g[0] for g in CLUSTER_GROUPS]}")
    groups = [g for g in CLUSTER_GROUPS if not only or g[0] in only]
    for gname, gw in groups:
        for lab, expr, lev in CLUSTER_SPECS:
            a = con.sql(f"""SELECT e.wid, e.mid, (e.tau // 604800)::INT wk,
                    (e.tau - e.t0)::DOUBLE gap, e.W, e.c_tok, e.past, e.past1, e.ln_npast,
                    ({expr})::DOUBLE y
                FROM read_parquet('{sql_path(ev_glob)}') e
                WHERE {gw} AND NOT e.updown AND ({expr}) IS NOT NULL""").fetchnumpy()
            y = np.asarray(a["y"], float)
            ok = np.isfinite(y)
            if ok.sum() < MIN_REG:
                continue
            c = np.asarray(a["c_tok"][ok], float)
            cols = [a["W"][ok].astype(float), c] + _price_bins(c)
            if lev:
                cols += [a["past"][ok].astype(float), a["past1"][ok].astype(float),
                         a["ln_npast"][ok].astype(float)]
            y, wid, mid, wk, gap = y[ok], a["wid"][ok], a["mid"][ok], a["wk"][ok], a["gap"][ok]
            del a, c
            X = np.column_stack(cols)
            del cols
            gc.collect()
            nm = ["W"] + [f"x{j}" for j in range(X.shape[1] - 1)]
            r1 = ols_lean(y, X, wid, mid, names=nm, pair_unique=True)
            r2 = ols_lean(y, X, wid, wk, names=nm)
            if lab.startswith("placed another"):
                rg = ols_lean(np.log1p(gap / 3600.0), X[:, :8].copy(), wid, mid, names=nm[:8],
                              pair_unique=True)
                print(f"{gname:13s}   diagnostic: log(1 + hours from bet to settlement) on winning, "
                      f"given the price: {fmt(rg,'W')}; median hours {np.median(gap)/3600:.1f}",
                      flush=True)
                res[f"{gname}|gap_on_W"] = [rg["coef"]["W"], rg["se"]["W"]]
            gi = np.searchsorted(GAP_EDGES, gap, "right")
            del gap
            Xg = np.column_stack([X] + [(gi == j).astype(float) for j in range(1, 7)])
            del X, gi
            gc.collect()
            r3 = ols_lean(y, Xg, wid, mid, names=nm + [f"g{j}" for j in range(1, 7)],
                          pair_unique=True)
            del Xg
            gc.collect()
            print(f"{gname:13s} {lab:52s} by account and market {fmt(r1,'W')} | "
                  f"by account and week of settlement {fmt(r2,'W')} | "
                  f"with time-since-bet bins {fmt(r3,'W')} | n={r1['n']:,} weeks={r2['clusters2']}",
                  flush=True)
            res[f"{gname}|{lab}"] = {"b": r1["coef"]["W"], "se_market": r1["se"]["W"],
                                     "se_week": r2["se"]["W"], "b_gap": r3["coef"]["W"],
                                     "se_gap": r3["se"]["W"], "n": r1["n"],
                                     "weeks": r2["clusters2"]}
    con.close()
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1)
    return res
