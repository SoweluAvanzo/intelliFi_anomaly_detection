"""Do the patterns depend on how much an account bets?

The tests of `panel`, `events` and `rounds` give one estimate per class of accounts. Here each pattern is
put against the size of the account that shows it.

Size. The size of an account is the dollars it typically puts on a bet: the median stake of its settled
bets (`events`: the purchases of the first hour of the account's first position in a market). The volume
an account trades is not used as the measure, because the patterns themselves produce volume (a position
sold early is traded twice), and neither is anything measured on the decisions under test. Total dollars
staked, dollars traded (`counterparty`: volume.parquet) and the number of own orders are reported next to
it, and the stake of the account's first `EARLY_BETS` bets gives a size fixed before the decisions.

  panel   selling positions in gain, adding to positions in loss (`panel_tests`): the coefficient of the
          main test by fifth of the accounts, and its interaction with the standardised log size, within
          account-day and within market-day-side; the same with other measures of size, with the size of
          the first bets on later days only, among the hand-operated accounts farthest from the thresholds
          of automation, and with the age of the account; what the pattern costs by size; and the
          accounts of each third of the account's own measure (`cost._own_measure`)
  events  betting again after a win (`event_tests`): size is the stake of the bet itself and the mean log
          stake of the account's earlier bets, both fixed before the outcome; a size measured on the
          whole record would depend on the outcome
  rounds  the side taken after a run of results (`round_tests`): size is the dollars of the bet, and the
          account's median bet in the rounds; a class with more than `MAX_ROUND_BETS` bets is estimated on
          the bets of one round in several, all the bets of a round staying together

These tests describe which accounts show a pattern. Size is not assigned: an account that bets more
differs in many ways, among them how long it has traded and how close it is to automation, and the checks
above address only those two.
"""
from __future__ import annotations

import gc
import glob
import itertools
import json

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

from . import CLASS_NAMES, DAY, connect, sql_path
from . import cost as _cost
from .estimators import fe_ols, mean_se, ols_lean
from .events import BASE, SKILL, _price_bins

STAKE_DECIMALS = 4             # stakes are compared after rounding to this many decimals of a dollar
N_GROUPS = 5                   # the accounts, or the bets, are split in this many groups by size
EARLY_BETS = 5                 # the size fixed in advance is the median stake of this many first bets
MIN_ROWS = 2000                # fewest rows for which an estimate is reported
MIN_ACCOUNTS = 30              # fewest accounts for which a group of accounts is reported
MIN_ROUND_BETS = 20            # round bets for an account's own typical bet in the rounds
MAX_EVENTS = 30_000_000        # a group of settled bets above this size is not estimated (memory)
MAX_ROUND_BETS = 8_000_000     # a class with more round bets is estimated on one round in several (memory)
PANEL_CLASSES = ("human", "automated")
EVENT_GROUPS = (("human", 0), ("occasional", 2), ("automated", 1))
PATTERNS = (("selling positions in gain", "sold_tk", "gain"), ("adding to positions in loss", "add_tk", "loss"))
# hand-operated accounts far from every threshold of the automation rules (`classify`)
STRICT = {"quiet6": 0.0, "fastx": 0.0, "tk_day_p90": 10.0, "mk_two_mdays": 0.0}
# the columns of `cost.panel_rows` that the tests read
PANEL_COLUMNS = ["wid", "d", "cidc", "ad", "mds", "cls", "gain", "loss", "sold_tk", "add_tk", "lval", "lage",
                 "tte", "ptok", "r", "wtok", "val", "grp"]
MEASURES = (("stake", "median stake of its settled bets"), ("staked", "dollars staked on its settled bets"),
            ("traded", "dollars traded"), ("held", "mean dollars held per position-day"),
            ("n_tk", "own orders"))


# ------------------------------------------------------------------------------------------------- size
def account_sizes(ev_glob, volume=None) -> pd.DataFrame:
    """Size of every account with a settled bet, indexed by account id.

      n_bets, staked, stake, won   settled bets, dollars staked on them, the median stake, dollars won
      early, t_early               median stake of the first `EARLY_BETS` bets and the time the last of them
                                   was placed (missing for an account with fewer bets)
      traded                       dollars traded over the record, with `volume` (volume.parquet)

    The event tables are read file by file; an account is in one file only."""
    files = sorted(glob.glob(str(ev_glob)))
    if not files:
        raise FileNotFoundError(f"no event table matches {ev_glob}")
    con = connect(memory_limit="3GB", threads=4)
    parts = [con.sql(f"""
      WITH e AS (SELECT wid, t0, round(exp(ls::DOUBLE), {STAKE_DECIMALS}) s, W::DOUBLE W, c_tok::DOUBLE c,
                        row_number() OVER (PARTITION BY wid ORDER BY t0, mid) k
                 FROM '{sql_path(f)}')
      SELECT wid, count(*) n_bets, sum(s) staked, median(s) stake, sum(s * (W - c) / c) won,
             median(s) FILTER (WHERE k <= {EARLY_BETS}) early,
             max(t0) FILTER (WHERE k = {EARLY_BETS}) t_early
      FROM e GROUP BY 1""").df() for f in files]
    a = pd.concat(parts, ignore_index=True)
    assert a.wid.is_unique
    a["t_early"] = a.t_early.astype("float64")              # missing for an account with fewer bets
    a.loc[a.t_early.isna(), "early"] = np.nan
    if volume:
        v = con.sql(f"SELECT wid, sum(usd)::DOUBLE traded FROM '{sql_path(volume)}' GROUP BY 1").df()
        a = a.merge(v, on="wid", how="left")
        a["traded"] = a.traded.astype("float64")
    else:
        a["traded"] = np.nan
    con.close()
    for c in ("stake", "early"):
        a[c] = np.round(a[c].to_numpy(float), STAKE_DECIMALS)
    return a.set_index("wid").sort_index()


def size_groups(x: pd.Series, k: int | None = None) -> tuple[pd.Series, np.ndarray]:
    """Group (0 the smallest) of each account by the quantiles of `x` over the accounts, and the edges
    (`k` groups, `N_GROUPS` when not given). An account on an edge is in the group that starts there, so
    accounts of the same size share a group and the groups need not hold the same number of accounts."""
    k = N_GROUPS if k is None else k
    x = x.dropna()
    edges = np.unique(np.round(np.quantile(x.to_numpy(float), np.arange(1, k) / k), STAKE_DECIMALS))
    g = np.searchsorted(edges, np.round(x.to_numpy(float), STAKE_DECIMALS), "right")
    return pd.Series(g, index=x.index, name="size_group"), edges


def zlog(x: pd.Series) -> pd.Series:
    """Log of a positive measure, standardised over the accounts that have it."""
    v = np.log(x[x > 0].astype(float))
    return ((v - v.mean()) / v.std(ddof=0)).rename("z")


def _ranges(edges, unit="dollars") -> list[str]:
    e = [f"{v:,.2f}" for v in edges]
    if not e:
        return [f"all {unit}"]
    return [f"under {e[0]} {unit}", *[f"{a} to {b}" for a, b in itertools.pairwise(e)],
            f"{e[-1]} {unit} or more"]


def _coef(r, name) -> dict:
    return {"b": r["coef"][name], "se": r["se"][name], "n": r["n"], "clusters": r["clusters"]}


def _pt(o, scale=100.0, digits=2) -> str:
    return _cost._ci(o["b"], o["se"], scale, digits) if o else "n/a"


# ------------------------------------------------------------------------------------- the decision panel
def _main(d, y, x) -> dict | None:
    """The coefficient of the main test on the rows of `d`: `y` on the status `x` within account-day, and
    within market-day-side with the value and the age of the position."""
    if len(d) < MIN_ROWS or d.wid.nunique() < max(MIN_ACCOUNTS, 2):
        return None
    a = fe_ols(d[y], d[[x]].to_numpy(float), fe=d.ad, cl=d.wid, names=[x])
    m = fe_ols(d[y], d[[x, "lval", "lage"]].to_numpy(float), fe=d.mds, cl=d.wid, cl2=d.cidc,
               names=[x, "lval", "lage"])
    return {"account_day": _coef(a, x), "market_day_side": _coef(m, x), "base": float(d[y].mean()),
            "rows": len(d), "accounts": int(d.wid.nunique())}


def _interaction(d, y, x, z, others=()) -> dict | None:
    """`y` on the status `x` and its product with the account-level column `z` (and with each column of
    `others`): within account-day, within account-day with the controls of the main test, and within
    market-day-side, where the columns themselves enter as well."""
    d = d[np.isfinite(d[z].to_numpy(float))]
    for o in others:
        d = d[np.isfinite(d[o].to_numpy(float))]
    if len(d) < MIN_ROWS or d.wid.nunique() < max(MIN_ACCOUNTS, 2):
        return None
    zs = [z, *others]
    X = np.column_stack([d[x], *[d[x] * d[c] for c in zs]]).astype(float)
    nm = [x, *[f"{x}:{c}" for c in zs]]
    ctrl = ["lval", "lage", "tte", "ptok"]
    a = fe_ols(d[y], X, fe=d.ad, cl=d.wid, names=nm)
    b = fe_ols(d[y], np.column_stack([X, d[ctrl].to_numpy(float)]), fe=d.ad, cl=d.wid, names=nm + ctrl)
    side = ["lval", "lage"]
    c = fe_ols(d[y], np.column_stack([X, d[zs].to_numpy(float), d[side].to_numpy(float)]), fe=d.mds,
               cl=d.wid, cl2=d.cidc, names=nm + zs + side)
    out = {"rows": len(d), "accounts": int(d.wid.nunique()), "main": _coef(a, x)}
    for c_ in zs:
        k = f"{x}:{c_}"
        out[c_] = {"account_day": _coef(a, k), "account_day_controls": _coef(b, k),
                   "market_day_side": _coef(c, k)}
    return out


def _attach(p, acct: pd.DataFrame, cols) -> None:
    """Add account-level columns of `acct` (indexed by account id) to the rows of `p`."""
    wid = p.wid.to_numpy()
    for c in cols:
        p[c] = acct[c].reindex(wid).to_numpy()


def panel_tests(panel_glob, acct_glob, mkid, px, ev_glob, out_json, lo=0.10, hi=0.90, gap_mk=None,
                fee_mk=None, volume=None) -> dict:
    """Selling in gain and adding in loss against the size of the account; prints the tables and writes
    `out_json`. `volume`: volume.parquet of `counterparty`, for the dollars traded."""
    p = _cost.panel_rows(panel_glob, acct_glob, mkid, px, lo, hi, gap_mk, fee_mk)
    p = p.loc[p.cls.isin(PANEL_CLASSES), PANEL_COLUMNS].reset_index(drop=True)
    gc.collect()
    con = connect(memory_limit="2GB", threads=4)
    sig = con.sql(f"""SELECT wid, n_tk, n_mkts, days_any, t0, quiet6, fastx, tk_day_p90,
                             coalesce(mk_two_mdays, 0) mk_two_mdays
                      FROM read_parquet('{sql_path(acct_glob)}')""").df().set_index("wid")
    con.close()
    acct = sig.join(account_sizes(ev_glob, volume), how="left")
    acct["held"] = p.groupby("wid").val.mean().reindex(acct.index)
    acct["strict"] = ((np.round(acct.quiet6, 9) <= STRICT["quiet6"]) & (np.round(acct.fastx, 9) <= STRICT["fastx"])
                      & (np.round(acct.tk_day_p90, 9) <= STRICT["tk_day_p90"])
                      & (acct.mk_two_mdays <= STRICT["mk_two_mdays"]))
    ad = p.ad.to_numpy()
    on_sale_day = (np.bincount(ad, weights=p.sold_tk.to_numpy(float)) > 0)[ad]
    resolved = np.isfinite(p.wtok.to_numpy())
    res = {"band": [lo, hi], "rows": len(p), "early_bets": EARLY_BETS, "strict": STRICT, "classes": {}}
    for c in PANEL_CLASSES:
        m = (p.cls == c).to_numpy()
        if m.sum() < MIN_ROWS:
            continue
        d = p[m].copy()
        a = acct.loc[np.unique(d.wid.to_numpy())].copy()
        o = res["classes"][c] = _panel_class(d, a, on_sale_day[m], resolved[m], c)
        o["rows"] = int(m.sum())
        del d
        gc.collect()
    res = _cost._clean(res)
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1)
    return res


def _panel_class(d, a, on_sale_day, resolved, name) -> dict:
    out = {"accounts": len(a), "accounts_with_a_settled_bet": int(a.stake.notna().sum())}
    has = d.wid.isin(a.index[a.stake.notna()]).to_numpy()
    out["rows_of_accounts_with_a_settled_bet"] = float(has.mean())
    print(f"\n######## {name}: position-days {len(d):,}; accounts {len(a):,}, with a settled bet "
          f"{out['accounts_with_a_settled_bet']:,} ({100 * a.stake.notna().mean():.1f}%), holding "
          f"{100 * has.mean():.1f}% of the position-days")
    qs = [0.1, 0.25, 0.5, 0.75, 0.9, 0.99]
    out["quantiles"] = {}
    for col, lab in MEASURES:
        v = a[col].dropna()
        if len(v):
            out["quantiles"][col] = [float(x) for x in v.quantile(qs)]
            print(f"   {lab:40s} quantiles 10/25/50/75/90/99: "
                  + ", ".join(f"{x:,.1f}" for x in out["quantiles"][col]))
    # the size of the account on every row, and its group
    sg, edges = size_groups(a.stake)
    a["sg"] = sg.reindex(a.index)
    for col, _ in MEASURES:
        a["z_" + col] = zlog(a[col]).reindex(a.index)
    a["z_early"] = zlog(a.early).reindex(a.index)
    _attach(d, a, ["sg", "strict", "t0", "t_early", "z_early"] + ["z_" + c for c, _ in MEASURES])
    labels = _ranges(edges)
    out["groups"] = {"edges": [float(e) for e in edges], "labels": labels}
    for title, y, x in PATTERNS:
        o = out[y] = {"by_group": [], "base": float(d[y].mean())}
        print(f"== {title}: points of probability, by fifth of the accounts ({MEASURES[0][1]}) ==")
        for g, lab in enumerate(labels):
            r = _main(d[d.sg == g], y, x)
            o["by_group"].append(r)
            if r:
                print(f"   {lab:34s} within account-day {_pt(r['account_day'])} | same market, day and side "
                      f"{_pt(r['market_day_side'])} | base {100 * r['base']:.1f}% | rows {r['rows']:,} | "
                      f"accounts {r['accounts']:,}")
        o["per_sd"] = {}
        print("   per standard deviation of the log of each measure of size (interaction with the status):")
        for col, lab in MEASURES:
            r = o["per_sd"][col] = _interaction(d, y, x, "z_" + col)
            if r:
                k = r["z_" + col]
                print(f"   {lab:40s} within account-day {_pt(k['account_day'])} | with controls "
                      f"{_pt(k['account_day_controls'])} | same market, day and side "
                      f"{_pt(k['market_day_side'])} | accounts {r['accounts']:,}")
        r = o["stake_and_orders"] = _interaction(d, y, x, "z_stake", others=("z_n_tk",))
        if r:
            print(f"   stake and own orders together: stake {_pt(r['z_stake']['account_day'])} | own orders "
                  f"{_pt(r['z_n_tk']['account_day'])}")
        # size fixed in advance: the first bets, and only the days after the last of them was placed
        later = d[d["d"].to_numpy() > d.t_early.to_numpy() // DAY]
        r = o["early_stake_later_days"] = _interaction(later, y, x, "z_early")
        if r:
            print(f"   stake of the first {EARLY_BETS} bets, days after them: "
                  f"{_pt(r['z_early']['account_day'])} | same market, day and side "
                  f"{_pt(r['z_early']['market_day_side'])} | rows {r['rows']:,} | accounts {r['accounts']:,}")
        if name == "human":
            st = d[d.strict.to_numpy(bool)]
            r = o["far_from_automation"] = _interaction(st, y, x, "z_stake")
            if r:
                print(f"   accounts far from the thresholds of automation ({int(a.strict.sum()):,} of "
                      f"{len(a):,}): {_pt(r['z_stake']['account_day'])} | same market, day and side "
                      f"{_pt(r['z_stake']['market_day_side'])} | status alone {_pt(r['main'])}")
        # age of the account: across accounts (its mean over the account's rows) and within an account
        d["lexp"] = np.log1p((d["d"].to_numpy() - d.t0.to_numpy() // DAY).clip(min=0))
        d["lexp_m"] = d.groupby("wid").lexp.transform("mean")
        for c_ in ("lexp", "lexp_m"):
            d[c_] = d[c_] - d[c_].mean()
        r = o["age"] = _interaction(d, y, x, "z_stake", others=("lexp", "lexp_m"))
        if r:
            print(f"   with the age of the account: stake {_pt(r['z_stake']['account_day'])} | log days "
                  f"since the first trade, within the account {_pt(r['lexp']['account_day'])} | mean of "
                  f"the account {_pt(r['lexp_m']['account_day'])}")
    # what the patterns cost, by size
    print("== return after the close by fifth of the accounts, cents per share (resolved markets) ==")
    out["cost_by_group"] = []
    for g, lab in enumerate(labels):
        e = d[(d.sg == g).to_numpy() & resolved]
        sd = d[(d.sg == g).to_numpy() & resolved & on_sale_day]
        if len(e) < _cost.MIN_ROWS or e.wid.nunique() < max(MIN_ACCOUNTS, 2):
            out["cost_by_group"].append(None)
            continue
        enough = sd.wid.nunique() >= max(MIN_ACCOUNTS, 2) and sd.cidc.nunique() >= 2
        four = _cost._four(sd, "r") if enough else {"means": {}, "n": {}}
        key = f"{_cost.GROUPS4[0]}|{_cost.GROUPS4[3]}"
        o = {"all_positions": _cost._mean(e, "r"), "sale_days": four, "rows": len(e)}
        out["cost_by_group"].append(o)
        print(f"   {lab:34s} all positions {_cost._ci(*_cost._bs(o['all_positions']))} | winner sold "
              f"minus loser kept {_cost._ci(*four[key][:2]) if key in four else 'n/a'} | rows {len(e):,}")
    out["own_measure"] = _own_measure(d, a, on_sale_day, resolved)
    return out


def _own_measure(d, a, on_sale_day, resolved) -> dict | None:
    """The accounts of each third of the account's own measure of selling gains before losses: how much
    they bet, and the return after the close of the four kinds of position on their sale days."""
    D = _cost._own_measure(d[on_sale_day])
    if len(D) < 3 * MIN_ACCOUNTS:
        return None
    third = _cost._thirds(D)
    t = a.join(D, how="inner").join(third)
    out = {"accounts": len(t), "share_of_accounts": len(t) / len(a),
           "share_of_position_days": float(d.wid.isin(t.index).mean()),
           "share_of_stake": float(t.staked.sum() / a.staked.sum()), "thirds": [], "rank_correlation": {}}
    print(f"== accounts with their own measure of selling gains before losses: {len(t):,} "
          f"({100 * out['share_of_accounts']:.1f}% of the accounts, {100 * out['share_of_position_days']:.1f}% "
          f"of the position-days, {100 * out['share_of_stake']:.1f}% of the dollars staked) ==")
    sd = d[on_sale_day & resolved]
    for k, nm in enumerate(("lowest third", "middle third", "highest third")):
        x = t[t.third == k]
        e = sd[sd.wid.isin(x.index)]
        o = {"accounts": len(x), "measure": float(x.D.mean()),
             "median": {c: float(x[c].median()) for c in ("stake", "staked", "traded", "n_bets", "n_tk",
                                                          "n_mkts", "days_any", "held")},
             "share_of_stake": float(x.staked.sum() / t.staked.sum()),
             "return_on_stake": float(x.won.sum() / x.staked.sum()),
             "means": {g: list(mean_se(e.r[e.grp == g].to_numpy(float), cl=e.cidc[e.grp == g].to_numpy(),
                                       cl2=e.wid[e.grp == g].to_numpy())[:2]) for g in _cost.GROUPS4}}
        out["thirds"].append(o)
        md = o["median"]
        print(f"   {nm:14s} measure {o['measure']:+.3f} | medians: stake {md['stake']:,.1f}, staked "
              f"{md['staked']:,.0f}, traded {md['traded']:,.0f}, bets {md['n_bets']:.0f}, own orders "
              f"{md['n_tk']:.0f}, markets {md['n_mkts']:.0f}, active days {md['days_any']:.0f} | "
              f"{100 * o['share_of_stake']:.1f}% of the stake | return on stake "
              f"{100 * o['return_on_stake']:+.2f}%")
        print("                  return after the close, cents: "
              + ", ".join(f"{g} {_cost._ci(*v)}" for g, v in o["means"].items()))
    for col, lab in MEASURES:
        ok = t[col].notna() & (t[col] > 0)
        if ok.sum() >= MIN_ACCOUNTS:
            rho = spearmanr(t.D[ok], t[col][ok])
            out["rank_correlation"][col] = [float(rho.statistic), float(rho.pvalue), int(ok.sum())]
            print(f"   rank correlation of the measure with the {lab}: {rho.statistic:+.3f} "
                  f"(p = {rho.pvalue:.2g}, accounts {int(ok.sum()):,})")
    ok = t.z_stake.notna() & t.z_n_tk.notna()
    if ok.sum() >= MIN_ACCOUNTS:
        r = fe_ols(t.D[ok], t.loc[ok, ["z_stake", "z_n_tk"]].to_numpy(float), names=["z_stake", "z_n_tk"])
        out["measure_on_size"] = {k: _coef(r, k) for k in ("z_stake", "z_n_tk")}
        print(f"   the measure on the standardised log stake {_pt(out['measure_on_size']['z_stake'])} and "
              f"own orders {_pt(out['measure_on_size']['z_n_tk'])}, points per standard deviation")
    return out


# ---------------------------------------------------------------------------------------- after a bet settles
def _events_reg(A, y, mask, extra=None) -> dict | None:
    """`y` on winning, the price paid, its bins and the columns of `extra`, as `events.tests` does."""
    m = mask & np.isfinite(y)
    for v in (extra or {}).values():
        m &= np.isfinite(v)
    if m.sum() < MIN_ROWS:
        return None
    c = A["c_tok"][m]
    cols = [A["W"][m].astype(np.float64), c.astype(np.float64)] + _price_bins(c)
    names = list(BASE)
    for k, v in (extra or {}).items():
        cols.append(np.asarray(v[m], np.float64))
        names.append(k)
    return ols_lean(y[m], np.column_stack(cols), A["wid"][m], A["mid"][m], names=names, pair_unique=True)


def event_tests(ev_glob, out_json) -> dict:
    """Betting again after a win against the size of the bet and of the account's earlier bets; prints the
    tables and writes `out_json`. The sample is that of the main test (no short up-or-down rounds)."""
    con = connect(memory_limit="3GB", threads=6)
    src = f"read_parquet('{sql_path(ev_glob)}')"
    cols = ["wid", "mid", "W", "c_tok", *SKILL, "ls", "rel_past", "any_post1", "any_pre1", "any_ent1",
            "ln_n7", "ln_npre7", "back30"]
    res = {}
    for name, code in EVENT_GROUPS:
        n = con.sql(f"SELECT count(*) FROM {src} WHERE clsc={code} AND NOT updown").fetchone()[0]
        if n < MIN_ROWS or n > MAX_EVENTS:
            continue
        A = con.sql(f"SELECT {', '.join(cols)} FROM {src} WHERE clsc={code} AND NOT updown").fetchnumpy()
        A = {k: (v.filled(np.nan) if isinstance(v, np.ma.MaskedArray) else v) for k, v in A.items()}
        every = np.ones(len(A["W"]), bool)
        ls = A["ls"].astype(np.float64)
        prev = ls - A["rel_past"].astype(np.float64)          # mean log stake of the earlier bets
        skill = {k: A[k] for k in SKILL}
        Y = {"any new bet within 1 day, change": (A["any_post1"] - A["any_pre1"]).astype(np.float64),
             "log(1+new bets) 7 days, change": (A["ln_n7"] - A["ln_npre7"]).astype(np.float64),
             "placed another bet within 30 days": A["back30"].astype(np.float64)}
        placebo = A["any_ent1"].astype(np.float64)
        o = res[name] = {"events": int(n), "accounts": len(np.unique(A["wid"])), "outcomes": {}}
        print(f"\n######## {name}: settled bets {n:,}; accounts {o['accounts']:,}; with an earlier bet "
              f"{int(np.isfinite(prev).sum()):,}")
        for size_name, v in (("stake of the bet", ls), ("mean stake of the account's earlier bets", prev)):
            dollars = np.round(np.exp(v), STAKE_DECIMALS)
            ok = np.isfinite(v)
            edges = np.unique(np.round(np.quantile(dollars[ok], np.arange(1, N_GROUPS) / N_GROUPS),
                                       STAKE_DECIMALS))
            grp = np.where(ok, np.searchsorted(edges, dollars, "right"), -1)
            z = (v - v[ok].mean()) / v[ok].std()
            so = o[size_name] = {"edges": [float(e) for e in edges], "labels": _ranges(edges), "by_group": {},
                                 "per_sd": {}}
            print(f"== after a win minus after a loss, by fifth of the settled bets ({size_name}) ==")
            for lab, y in Y.items():
                ctrl = skill if lab.startswith("placed") else {}
                rows = []
                for g, rng_ in enumerate(so["labels"]):
                    r = _events_reg(A, y, grp == g, ctrl)
                    pl = _events_reg(A, placebo, grp == g, skill) if lab.startswith("any") else None
                    rows.append({"w": _coef(r, "W") if r else None,
                                 "placebo_before_the_bet": _coef(pl, "W") if pl else None})
                    if r:
                        print(f"   {lab:36s} {rng_:34s} {_pt(rows[-1]['w'])}"
                              + (f" | placebo before the bet {_pt(rows[-1]['placebo_before_the_bet'])}"
                                 if pl else "") + f" | n={r['n']:,}")
                so["by_group"][lab] = rows
                c = A["c_tok"].astype(np.float64)
                inter = {"z": z, "W:z": A["W"] * z, "c_tok:z": c * z, **ctrl}
                r = _events_reg(A, y, every, inter)
                so["per_sd"][lab] = _coef(r, "W:z") if r else None
                line = f"   {lab:36s} per standard deviation of the log size: {_pt(so['per_sd'][lab])}"
                if lab.startswith("any"):
                    pl = _events_reg(A, placebo, every, {**inter, **skill})
                    so["per_sd"][lab + ", placebo before the bet"] = _coef(pl, "W:z") if pl else None
                    line += f" | placebo before the bet {_pt(so['per_sd'][lab + ', placebo before the bet'])}"
                print(line)
            del dollars, grp
        # the size of the account's bets and how many it has settled, together
        zp = (prev - np.nanmean(prev)) / np.nanstd(prev)
        le = A["ln_npast"].astype(np.float64) - float(A["ln_npast"].mean())
        c = A["c_tok"].astype(np.float64)
        y = Y["any new bet within 1 day, change"]
        r = _events_reg(A, y, every, {"z": zp, "e": le, "W:z": A["W"] * zp, "W:e": A["W"] * le,
                                      "c_tok:z": c * zp, "c_tok:e": c * le})
        if r:
            o["stake_and_experience"] = {"W:z": _coef(r, "W:z"), "W:e": _coef(r, "W:e")}
            print(f"   any new bet within 1 day, change: earlier stake {_pt(_coef(r, 'W:z'))} per standard "
                  f"deviation | log(1 + earlier settled bets) {_pt(_coef(r, 'W:e'))} per unit")
        del A, Y
        gc.collect()
    con.close()
    res = _cost._clean(res)
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1)
    return res


# ------------------------------------------------------------------------------------------------- rounds
def round_tests(bets_glob, out_json) -> dict:
    """The side of a round bet after the last result against the dollars of the bet and the account's
    typical bet in the rounds; prints the tables and writes `out_json`."""
    con = connect(memory_limit="3GB", threads=6)
    src = f"read_parquet('{sql_path(bets_glob)}')"
    res = {}
    for ci in (0, 1, 2):
        n_all = con.sql(f"SELECT count(*) FROM {src} WHERE clsc={ci}").fetchone()[0]
        if n_all < MIN_ROWS:
            continue
        # a class with more bets than `MAX_ROUND_BETS` is estimated on the bets of every `step`-th round
        step = int(np.ceil(n_all / MAX_ROUND_BETS))
        b = con.sql(f"SELECT wid, rnd, streak, up, side, c_tok, qty FROM {src} "
                    f"WHERE clsc={ci} AND rnd % {step} = 0").df()
        b["y"] = (b.side > 0).astype(np.float64)
        b["prev_up"] = (b.streak > 0).astype(np.float64)
        b["against"] = (np.sign(b.streak) != b.side).astype(np.float64)
        b["ret"] = np.where(b.side > 0, b.up, 1 - b.up) - b.c_tok.astype(np.float64)
        b["usd"] = np.round(b.qty.astype(np.float64) * b.c_tok.astype(np.float64), STAKE_DECIMALS)
        d = b[b.usd > 0]
        del b
        if len(d) < MIN_ROWS:
            continue
        name = CLASS_NAMES[ci]
        edges = np.unique(np.round(np.quantile(d.usd.to_numpy(), np.arange(1, N_GROUPS) / N_GROUPS),
                                   STAKE_DECIMALS))
        grp = np.searchsorted(edges, d.usd.to_numpy(), "right")
        o = res[name] = {"bets": len(d), "bets_of_the_class": int(n_all), "one_round_in": step,
                         "accounts": int(d.wid.nunique()), "edges": [float(e) for e in edges],
                         "labels": _ranges(edges), "by_group": []}
        print(f"\n######## {name}: round bets {len(d):,}"
              + (f" (the bets of one round in {step}, of {n_all:,})" if step > 1 else "")
              + f"; accounts {o['accounts']:,}; median bet {d.usd.median():,.2f} dollars")
        print("== P(bet Up) after an Up result minus after a Down result, by fifth of the bets (dollars "
              "of the bet) ==")
        for g, lab in enumerate(o["labels"]):
            e = d[grp == g]
            if len(e) < MIN_ROWS:
                o["by_group"].append(None)
                continue
            x = e[["prev_up"]].to_numpy()
            r0 = fe_ols(e.y, x, cl=e.wid, cl2=e.rnd, names=["prev_up"])
            r1 = fe_ols(e.y, x, fe=e.wid, cl=e.wid, cl2=e.rnd, names=["prev_up"])
            r2 = fe_ols(e.ret, e[["against"]].to_numpy(), cl=e.rnd, cl2=e.wid, names=["against"])
            row = {"plain": _coef(r0, "prev_up"), "within_account": _coef(r1, "prev_up"),
                   "against_minus_with_return": _coef(r2, "against"), "mean_return": float(e.ret.mean()),
                   "with_last_result": float(1 - e.against.mean()), "bets": len(e),
                   "accounts": int(e.wid.nunique())}
            o["by_group"].append(row)
            print(f"   {lab:34s} plain {_pt(row['plain'])} | within account {_pt(row['within_account'])} | "
                  f"with the last result {100 * row['with_last_result']:.1f}% | return per share "
                  f"{100 * row['mean_return']:+.2f} cents, against minus with "
                  f"{_pt(row['against_minus_with_return'])} | bets {len(e):,}")
        z = np.log(d.usd.to_numpy())
        z = (z - z.mean()) / z.std()
        pu = d.prev_up.to_numpy()
        r = fe_ols(d.y, np.column_stack([pu, pu * z, z]), fe=d.wid, cl=d.wid, cl2=d.rnd,
                   names=["prev_up", "prev_up:z", "z"])
        o["per_sd_bet"] = _coef(r, "prev_up:z")
        # the account's typical bet in the rounds
        a = d.groupby("wid").usd.agg(["median", "size"])
        a = a[a["size"] >= MIN_ROUND_BETS]
        line = f"   per standard deviation of the log dollars of the bet, within account: {_pt(o['per_sd_bet'])}"
        if len(a) >= MIN_ACCOUNTS:
            za = zlog(np.round(a["median"], STAKE_DECIMALS)).reindex(d.wid).to_numpy()
            ok = np.isfinite(za)
            r = fe_ols(d.y[ok], np.column_stack([pu[ok], pu[ok] * za[ok]]), fe=d.wid[ok], cl=d.wid[ok],
                       cl2=d.rnd[ok], names=["prev_up", "prev_up:z"])
            o["per_sd_account"] = {**_coef(r, "prev_up:z"), "accounts": len(a)}
            line += (f" | of the account's median round bet ({len(a):,} accounts with {MIN_ROUND_BETS} bets "
                     f"or more): {_pt(o['per_sd_account'])}")
        print(line, flush=True)
        del d
        gc.collect()
    con.close()
    res = _cost._clean(res)
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1)
    return res
