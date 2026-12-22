"""Streaks in the 5- and 15-minute up-or-down rounds: the round table, the bets, and the tests.

A round is a market on whether a price ends a window of 5 or 15 minutes above its start. Its name carries
the asset, the length and the start of the window (`<asset>-updown-<5m|15m>-<start, epoch seconds>`), so the
rounds of an asset and a length form a sequence, one starting when the previous one ends.

The streak before a round is the run of identical results of the rounds just before it: +2 after two Up
results, -1 after a single Down. It is defined only when the previous round is the one that ended as this
one began and its result is known; a gap in the sequence or an unknown result restarts the count.

A bet is the first trade of an account in a round, placed by its own order after the window began. The
tests put the side of the bet on the last result. They do not control for the price paid, because Up opens
cheaper after Up results and conditioning on the price would select the side mechanically; the last block
controls instead for the round's opening price, measured on the bets other accounts placed in its first
seconds.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
from scipy.stats import binomtest

from . import AMOUNT_DECIMALS, CLASS_CODE_SQL, CLASS_NAMES, PAYOFF1_SQL, connect, sql_path
from .estimators import fe_ols, fmt

ROUND_SLUG = r"^[a-z]+-updown-(5m|15m)-[0-9]+$"
STREAK_CAP = 6                 # streaks are capped at this length in the tests
OPEN_SECONDS = 10              # the opening price of a round is taken from its first seconds
OPEN_MIN_BETS = 3              # and needs at least this many bets
MIN_BETS = 2000                # fewest bets for which an estimate is reported
NAMES = list(CLASS_NAMES)


def near_even(c_tok) -> np.ndarray:
    """True for a price paid between 0.45 and 0.55. The price is stored in single precision, in which 0.45
    and 0.55 are not exact, so it is compared after rounding."""
    paid = np.round(np.asarray(c_tok, dtype=np.float64), AMOUNT_DECIMALS)
    return (paid >= 0.45) & (paid <= 0.55)


def market_ids(mk, out) -> int:
    """Integer id of every market of a record, in the order of the market identifier."""
    con = connect()
    con.execute(f"""COPY (SELECT cid, (row_number() OVER (ORDER BY cid) - 1)::INT mid
                   FROM '{sql_path(mk)}') TO '{sql_path(out)}' (FORMAT PARQUET)""")
    n = con.sql(f"SELECT count(*) FROM '{sql_path(out)}'").fetchone()[0]
    print("markets", n)
    return n


def streaks(t_start, up, h) -> np.ndarray:
    """Streak before each round of one sequence (one asset, one length), in order of start time.

    t_start: start of each window; up: 1.0, 0.0 or nan (result unknown); h: length of the window in
    seconds. Returns nan where the streak is undefined."""
    t = np.asarray(t_start)
    u = np.asarray(up, float)
    s = np.full(len(t), np.nan)
    run = 0.0
    for i in range(len(t)):
        if i > 0 and t[i - 1] == t[i] - h and not np.isnan(u[i - 1]):
            prev = 1.0 if u[i - 1] == 1 else -1.0
            extends = run != 0 and np.sign(run) == prev and i > 1 and t[i - 2] == t[i - 1] - h
            run = prev * (abs(run) + 1) if extends else prev
            s[i] = run
        else:
            run = 0.0
    return s


def rounds_table(mk, out) -> int:
    """Rounds with a defined streak and a known result, from the market table `mk`.

    Columns: cid, asset, hz ('5m' or '15m'), t_start, up, h (seconds), streak, rnd (integer id)."""
    con = connect()
    r = con.sql(f"""SELECT cid, regexp_extract(slug,'^([a-z]+)-updown',1) asset,
        regexp_extract(slug,'-updown-([0-9a-z]+)-',1) hz,
        CAST(regexp_extract(slug,'-([0-9]+)$',1) AS BIGINT) t_start,
        {PAYOFF1_SQL} up
      FROM '{sql_path(mk)}' WHERE regexp_matches(slug,'{ROUND_SLUG}') ORDER BY 2,3,4,1""").df()
    r["h"] = np.where(r.hz == "5m", 300, 900)
    r["streak"] = np.nan
    for (_, _), g in r.groupby(["asset", "hz"]):
        r.loc[g.index, "streak"] = streaks(g.t_start.to_numpy(), g.up.to_numpy(float),
                                           int(g.h.iloc[0]))
    r = r[r.streak.notna() & r.up.notna()].copy()
    r["rnd"] = np.arange(len(r), dtype=np.int32)
    r.to_parquet(out)
    print("rounds", len(r))
    return len(r)


def bets(class_dir, rounds, acct, out) -> tuple:
    """Bets of one group of accounts in the rounds: the first opening trade of the account in a round,
    by its own order, inside the round's window."""
    con = connect(memory_limit="3GB", threads=4)
    con.execute(f"""COPY (
      SELECT a.wid, {CLASS_CODE_SQL} clsc,
             m.rnd::INT rnd, (m.hz='15m')::TINYINT h15, m.streak::TINYINT streak, m.up::TINYINT up,
             (e.ts - m.t_start)::INT t_rel, e.side::TINYINT side, e.pe::FLOAT pe,
             e.c_tok::FLOAT c_tok, e.qty::FLOAT qty
      FROM '{sql_path(class_dir)}/entries.parquet' e JOIN '{sql_path(acct)}' a USING(wallet)
      JOIN '{sql_path(rounds)}' m USING(cid)
      WHERE a.main AND e.rl='T' AND e.ts >= m.t_start AND e.ts < m.t_start + m.h)
      TO '{sql_path(out)}' (FORMAT PARQUET)""")
    res = con.sql(f"SELECT count(*), count(DISTINCT wid), count(DISTINCT rnd) "
                  f"FROM '{sql_path(out)}'").fetchone()
    print(res)
    return res


def tests(bets_glob, rounds, out_json, certain=None) -> dict:
    """Side of the bet against the previous results; prints the tables and writes `out_json`.

    With `certain` (parquet of account ids) only the listed accounts stay "automated"; the other automated
    accounts are moved to "unclassified"."""
    con = connect(memory_limit="3GB", threads=6)
    mk = con.sql(f"SELECT * FROM '{sql_path(rounds)}'").df()
    mk["prev_up"] = (mk.streak > 0).astype(float)
    mk["sc"] = mk.streak.clip(-STREAK_CAP, STREAK_CAP)
    res = {"rounds": len(mk)}
    tab = mk.groupby("sc").agg(rounds=("up", "size"), up_rate=("up", "mean")).round(4)
    print(f"rounds with a known previous result: {len(mk):,}\n"
          "Share of rounds that end Up, by streak before the round:")
    print(tab.T.to_string())
    # do results reverse? rounds of different assets that start together share a cluster
    for nm, m_ in [("all", mk), ("5m", mk[mk.hz == "5m"]), ("15m", mk[mk.hz == "15m"])]:
        if len(m_) == 0:                       # a record without rounds of this length
            continue
        r_ = fe_ols(m_.up, m_[["prev_up"]].to_numpy(), cl=m_.t_start, names=["prev_up"])
        r2_ = fe_ols(m_.up, m_[["sc"]].to_numpy(), cl=m_.t_start, names=["sc"])
        print(f"   {nm}: rounds {len(m_):,}; P(Up) after Up minus after Down {fmt(r_,'prev_up')}; "
              f"per extra result {fmt(r2_,'sc')}")
        res["coin_" + nm] = [r_["coef"]["prev_up"], r_["se"]["prev_up"], len(m_)]
    b = con.sql(f"SELECT wid, clsc, rnd, h15, streak, up, t_rel, side, pe, c_tok "
                f"FROM read_parquet('{sql_path(bets_glob)}')").df()
    con.close()
    if certain:
        sw = pd.read_parquet(certain).wid.to_numpy()
        b.loc[(b.clsc == 1) & ~b.wid.isin(sw), "clsc"] = 3
    f4 = np.float32
    b["y"] = (b.side > 0).astype(f4)
    b["sc"] = b.streak.clip(-STREAK_CAP, STREAK_CAP).astype(f4)
    b["W"] = np.where(b.side > 0, b.up, 1 - b.up).astype(f4)
    b["ret"] = (b.W - b.c_tok).astype(f4)
    b["against"] = (np.sign(b.streak) != b.side).astype(f4)
    b["prev_up"] = (b.streak > 0).astype(f4)
    print(f"\nbets {len(b):,}; accounts {b.wid.nunique():,}; rounds {b.rnd.nunique():,}")
    sm = b.groupby("clsc").agg(
        bets=("y", "size"), accounts=("wid", "nunique"), up_share=("y", "mean"),
        mean_price=("c_tok", "mean"), ret=("ret", "mean"),
        first_min=("t_rel", lambda x: (x <= 60).mean())).round(4)
    sm.index = [NAMES[i] for i in sm.index]
    print(sm.to_string())
    res["classes"] = sm.reset_index().to_dict("records")
    # does the price of Up at the start of a round already carry the reversal?
    o = b[b.t_rel <= 60]
    op = o.groupby("sc").agg(bets=("pe", "size"), price_up=("pe", "mean"),
                             up_rate=("up", "mean")).round(4)
    op["up_minus_price"] = (op.up_rate - op.price_up).round(4)
    print("\nPrice of Up paid in the first 60 seconds, and how often Up happened, "
          "by streak before the round:")
    print(op.T.to_string())
    rg = fe_ols((o.up - o.pe).to_numpy(), o[["sc"]].to_numpy(), cl=o.rnd.to_numpy(), names=["sc"])
    rp = fe_ols(o.pe.to_numpy(), o[["sc"]].to_numpy(), cl=o.rnd.to_numpy(), names=["sc"])
    print(f"slope of the opening price of Up on the streak {fmt(rp,'sc')}; "
          f"slope of (Up happened minus price) on the streak {fmt(rg,'sc')}")
    res["opening"] = {"price_slope": [rp["coef"]["sc"], rp["se"]["sc"]],
                      "gap_slope": [rg["coef"]["sc"], rg["se"]["sc"]]}
    del o
    res["lean"] = {}
    Y, PU, SC, WID, RND, CLS = (b[c].to_numpy() for c in ["y", "prev_up", "sc", "wid", "rnd", "clsc"])
    subs = [("all rounds", None), ("5-minute rounds", (b.h15 == 0).to_numpy()),
            ("15-minute rounds", (b.h15 == 1).to_numpy()),
            ("first 60 seconds", (b.t_rel <= 60).to_numpy()),
            ("price paid within 0.45-0.55", near_even(b.c_tok.to_numpy())),
            ("after a single result (streak +1 or -1)", (b.streak.abs() == 1).to_numpy())]
    for lab_, msk in subs:
        for ci in [0, 1, 2]:
            m = (CLS == ci) if msk is None else (msk & (CLS == ci))
            n_ = int(m.sum())
            if n_ < MIN_BETS:
                continue
            y_, w_, r_ = Y[m], WID[m], RND[m]
            x1 = PU[m].astype(np.float64)[:, None]
            x2 = SC[m].astype(np.float64)[:, None]
            r0 = fe_ols(y_, x1, cl=w_, cl2=r_, names=["prev_up"])
            r1 = fe_ols(y_, x1, fe=w_, cl=w_, cl2=r_, names=["prev_up"])
            r2 = fe_ols(y_, x2, fe=w_, cl=w_, cl2=r_, names=["sc"])
            na_ = len(np.unique(w_))
            print(f"   {lab_:40s} {NAMES[ci]:11s} plain {fmt(r0,'prev_up')} | "
                  f"within account {fmt(r1,'prev_up')} | per extra result {fmt(r2,'sc')} | "
                  f"bets {n_:,} accounts {na_:,}", flush=True)
            res["lean"][lab_ + "|" + NAMES[ci]] = {
                "plain": [r0["coef"]["prev_up"], r0["se"]["prev_up"]],
                "within": [r1["coef"]["prev_up"], r1["se"]["prev_up"]],
                "streak": [r2["coef"]["sc"], r2["se"]["sc"]], "n": n_, "accounts": na_}
            del y_, w_, r_, x1, x2
        m = (CLS <= 1) if msk is None else (msk & (CLS <= 1))
        if not m.any():
            continue
        H = (CLS[m] == 0).astype(np.float64)
        pu = PU[m].astype(np.float64)
        ri = fe_ols(Y[m], np.column_stack([pu, pu * H]), fe=WID[m], cl=WID[m], cl2=RND[m],
                    names=["prev_up", "pH"])
        print(f"   {lab_:40s} human minus automated, within account: {fmt(ri,'pH')}", flush=True)
        res["lean"][lab_ + "|diff"] = [ri["coef"]["pH"], ri["se"]["pH"]]
        del m, H, pu
    del subs
    print()
    res["ret"] = {}
    res["by_streak"] = {}
    res["per_account"] = {}
    for ci in [0, 1, 2, 3]:
        d = b[b.clsc == ci]
        if len(d) == 0:
            continue
        r3 = fe_ols(d["ret"].to_numpy(), d[["against"]].to_numpy(), cl=d["rnd"].to_numpy(),
                    cl2=d["wid"].to_numpy(), names=["against"])
        byst = d.groupby("sc").agg(n=("y", "size"), up=("y", "mean")).round(4)
        print(f"--- {NAMES[ci]}: return per share, bets against the last result minus bets with it: "
              f"{fmt(r3,'against')} (mean return {d.ret.mean():+.4f}); "
              f"share with the last result {1-d.against.mean():.4f}")
        print("    P(bet Up) by streak: "
              + "  ".join(f"{int(k):+d}:{v.up:.3f}({int(v.n)})" for k, v in byst.iterrows()))
        res["ret"][NAMES[ci]] = [r3["coef"]["against"], r3["se"]["against"], float(d.ret.mean())]
        res["by_streak"][NAMES[ci]] = byst.reset_index().to_dict("records")
    g = b.assign(wth=1 - b.against).groupby(["clsc", "wid"]).wth.agg(["mean", "size"]).reset_index()
    g = g[g["size"] >= 20]
    for ci in [0, 1, 2]:
        x = g[g.clsc == ci]["mean"]
        k = int((x > 0.5).sum())
        n_ = int((x != 0.5).sum())
        if n_ == 0:
            continue
        print(f"   per account, share of bets with the last result ({NAMES[ci]}): "
              f"accounts {len(x):,}, median {x.median():.3f}, above one half {k/n_:.3f} "
              f"(sign test p={binomtest(k, n_, 0.5).pvalue:.3g})")
        res["per_account"][NAMES[ci]] = {"accounts": len(x), "median": float(x.median()),
                                         "share_above": k / n_}
    # The last result or the price? Up opens slightly cheaper after Up results, so an account that
    # simply buys the cheaper side would also appear to follow the last result. Opening price of a
    # round: mean price of Up over the bets placed in its first seconds. An account has one bet per
    # round, so for the bets placed after those seconds that price comes from other accounts and is
    # known before the bet.
    print("\nSide of the bet on the last result AND on the opening price of Up (within account), "
          f"bets placed after the first {OPEN_SECONDS} seconds:")
    TR = b.t_rel.to_numpy()
    PE = b.pe.to_numpy(np.float64)
    NR = int(RND.max()) + 1
    e = TR <= OPEN_SECONDS
    gs = np.bincount(RND[e], weights=PE[e], minlength=NR)
    gn = np.bincount(RND[e], minlength=NR)
    lt = (TR > OPEN_SECONDS) & (gn[RND] >= OPEN_MIN_BETS)
    PO = gs[RND[lt]] / gn[RND[lt]] - 0.5
    yl, pl, wl, rl_, cl_ = Y[lt], PU[lt].astype(np.float64), WID[lt], RND[lt], CLS[lt]
    res["price_or_result"] = {"bets": int(lt.sum()),
                              "open_price_after_up": float(PO[pl == 1].mean() + 0.5),
                              "open_price_after_down": float(PO[pl == 0].mean() + 0.5)}
    print(f"   bets {int(lt.sum()):,}; mean opening price of Up after Up "
          f"{PO[pl == 1].mean() + 0.5:.4f}, after Down {PO[pl == 0].mean() + 0.5:.4f}")
    for ci in [0, 1, 2]:
        m = cl_ == ci
        if m.sum() < MIN_BETS:
            continue
        ra = fe_ols(yl[m], pl[m][:, None], fe=wl[m], cl=wl[m], cl2=rl_[m], names=["prev_up"])
        rb = fe_ols(yl[m], np.column_stack([pl[m], PO[m]]), fe=wl[m], cl=wl[m], cl2=rl_[m],
                    names=["prev_up", "p_open"])
        print(f"   {NAMES[ci]:11s} last result alone {fmt(ra,'prev_up')} | with the opening price: "
              f"last result {fmt(rb,'prev_up')}, price of Up (per 0.01) "
              f"{fmt(rb,'p_open',scale=0.01)} | bets {int(m.sum()):,}", flush=True)
        res["price_or_result"][NAMES[ci]] = {
            "alone": [ra["coef"]["prev_up"], ra["se"]["prev_up"]],
            "with_price": [rb["coef"]["prev_up"], rb["se"]["prev_up"]],
            "price": [rb["coef"]["p_open"], rb["se"]["p_open"]], "n": int(m.sum())}
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1, default=float)
    return res
