"""Manipulation test of a fee exemption for corrective trades (negRisk families, v2 tape).

The rule under test waives the taker fee of a trade that narrows |S-1| while a mispricing episode is open
(`intellifi.correction`: S is the sum of the last YES prices of a family; an episode opens when |S-1| exceeds
HIGH and closes when it falls below LOW). S is built from last trade prices, so a trade of any size moves it.
The test measures, on the recorded trades:

  * how much capital the trades that opened the recorded episodes put at risk, and the fees waived in the
    episodes they opened (what a gap costs to open against what it unlocks);
  * how often a single small trade widens the gap by several cents, and in how many families;
  * the fees paid on trades that are not exempt and exceed the cost of opening a gap (what a trader who opened
    gaps on purpose could have had waived);
  * what four identity- or time-based guards keep of the exemption (a daily cap per account, one claim per
    account, family and interval, a minimum age of the gap, no exemption for the account that opened the gap);
  * a variant in which the fees waived in a gap cannot exceed `alpha` times the fees paid by the trades that
    widened it. With alpha <= 1 - (largest rebate share), a trader who widens a gap with its own trades pays
    at least as much in fees, net of the rebate on them, as the variant can waive.

Nothing here observes the order book. Whether a trade at a chosen price can be executed at a chosen moment is
not recorded on-chain; the test reports what the recorded trades did and states that limit in its output.

`_run_state_loop` repeats the episode logic of `correction._run_money_loop` trade for trade and returns the
state per trade, so its totals must equal that pass; `abuse_test` checks this before reporting anything.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from .correction import HIGH, LOW, MIN_CAND, STALE

NAN = float("nan")
ALPHA = 0.75                       # 1 - largest rebate share of the pooled rule (0.25)
COST_STEPS = (0.1, 1.0, 5.0, 10.0, 100.0)
FEE_STEPS = (0.0, 0.01, 0.1, 1.0, 5.0, 10.0, 50.0, 100.0, 1000.0)
JUMP_STEPS = (0.02, 0.05, 0.10)
NARROW_STEPS = (1e-9, 1e-6, 1e-4, 1e-3, 1e-2)     # fall of the gap, in price units (0.01 = one cent)
QS = (0.1, 0.25, 0.5, 0.75, 0.9, 0.99)


def _run_state_loop(fid, tid, wid, ts, price, fee, ncand, nw, high, low, min_cand, stale, alpha, rnd=False):
    """Episode pass with the state of every trade kept.

    Per trade: `Sb`, `Sa` (price sum before and after; NaN when the family is incomplete or stale), `prevp` and
    `nextp` (the token's previous and next trade price), `ep` (index of the open episode, -1 outside), `opener`
    (the trade that opened it), `exempt` (narrows the gap inside an episode: the rule under test), `mag` (the
    fall of the gap, as the pass compared it; NaN for a trade that is not scored), and the fee waived under two
    budget variants. `wA`: the budget is alpha times the fees of the trades that widened the gap
    on the same side of 1 since the sum was last within `low`. `wB`: alpha times the fees of the trade that
    opened the episode and of the trades that widened the gap while it was open.

    With `rnd` the gaps and their change are rounded to 1e-9 before they are compared, so a gap of exactly 5 or
    2 cents is treated the same way whatever the order in which the prices are added. Without it the pass is the
    reference pass, in which such ties fall on either side by floating-point rounding."""
    N = len(fid)
    Sb = np.full(N, np.nan); Sa = np.full(N, np.nan)
    prevp = np.full(N, np.nan); nextp = np.full(N, np.nan)
    ep = np.full(N, -1, dtype=np.int32)
    opener = np.zeros(N, dtype=bool); exempt = np.zeros(N, dtype=bool)
    wA = np.zeros(N); wB = np.zeros(N)
    mag_all = np.full(N, np.nan)
    ep_open, ep_close = [], []
    ep_wins = [0] * nw
    n_scored = n_corr = n_anti = n_ep = 0

    i = 0
    while i < N:
        f = fid[i]
        j = i
        while j < N and fid[j] == f:
            j += 1
        nc = ncand[int(f)]
        if nc >= min_cand:
            n = j - i
            tl = tid[i:j].tolist(); sl = ts[i:j].tolist(); pl = price[i:j].tolist()
            fl = fee[i:j].tolist(); wl = wid[i:j].tolist()
            sbl = [NAN] * n; sal = [NAN] * n; ppl = [NAN] * n; npl = [NAN] * n
            epl = [-1] * n; opl = [False] * n; exl = [False] * n; wal = [0.0] * n; wbl = [0.0] * n
            mgl = [NAN] * n
            last, lts, lastk = {}, {}, {}
            in_ep = False
            cur = -1
            corr_ep = {}
            potA = 0.0; sideA = 0; potB = 0.0
            for k in range(n):
                t = tl[k]; now = sl[k]; p = pl[k]
                full_before = len(last) == nc
                sb = sum(last.values()) if (full_before and all(now - lts[x] <= stale for x in lts)) else None
                if t in last:
                    ppl[k] = last[t]; npl[lastk[t]] = p
                last[t] = p; lts[t] = now; lastk[t] = k
                if len(last) < nc:
                    continue
                sa = sum(last.values()) if all(now - lts[x] <= stale for x in lts) else None
                if sb is not None:
                    sbl[k] = sb
                if sa is not None:
                    sal[k] = sa
                if sb is None or sa is None:
                    if sa is not None and not in_ep and (round(abs(sa - 1), 9) if rnd else abs(sa - 1)) > high:
                        in_ep = True; corr_ep = {}
                        cur = len(ep_open); ep_open.append(i + k); ep_close.append(-1)
                        opl[k] = True; epl[k] = cur
                        potB = alpha * fl[k]
                    continue
                db = abs(sb - 1); da = abs(sa - 1); mag = db - da
                if rnd:
                    db = round(db, 9); da = round(da, 9); mag = round(db - da, 9)
                n_scored += 1
                mgl[k] = mag
                fe = fl[k]
                if mag > 0:
                    n_corr += 1
                elif mag < 0:
                    n_anti += 1
                    side = 1 if sa > 1 else -1
                    if side != sideA:
                        potA = 0.0; sideA = side
                    potA += alpha * fe
                if not in_ep and da > high:
                    in_ep = True; corr_ep = {}
                    cur = len(ep_open); ep_open.append(i + k); ep_close.append(-1)
                    opl[k] = True
                    potB = alpha * fe if mag < 0 else 0.0
                elif in_ep and mag < 0:
                    potB += alpha * fe
                if in_ep:
                    epl[k] = cur
                    if mag > 0:
                        w = wl[k]
                        corr_ep[w] = corr_ep.get(w, 0) + mag
                        exl[k] = True
                        if potA > 0.0 and sideA == (1 if sb > 1 else -1):
                            x = fe if fe < potA else potA
                            wal[k] = x; potA -= x
                        if potB > 0.0:
                            x = fe if fe < potB else potB
                            wbl[k] = x; potB -= x
                    if da < low:
                        top = max(corr_ep, key=corr_ep.get) if corr_ep else -1
                        if top >= 0:
                            ep_wins[top] += 1
                        ep_close[cur] = i + k
                        n_ep += 1; in_ep = False; potB = 0.0
                if da < low:
                    potA = 0.0; sideA = 0
            Sb[i:j] = sbl; Sa[i:j] = sal; prevp[i:j] = ppl; nextp[i:j] = npl
            ep[i:j] = epl; opener[i:j] = opl; exempt[i:j] = exl; wA[i:j] = wal; wB[i:j] = wbl
            mag_all[i:j] = mgl
        i = j
    return {"Sb": Sb, "Sa": Sa, "prevp": prevp, "nextp": nextp, "ep": ep, "opener": opener, "exempt": exempt,
            "wA": wA, "wB": wB, "mag": mag_all, "ep_open": np.asarray(ep_open, dtype=np.int64),
            "ep_close": np.asarray(ep_close, dtype=np.int64), "ep_wins": np.asarray(ep_wins, dtype=np.int64),
            "n_scored": n_scored, "n_corr": n_corr, "n_anti": n_anti, "n_ep": n_ep}


def _q(x, qs=QS):
    x = np.asarray(x, dtype=float)
    if x.size == 0:
        return {f"p{round(100 * q):02d}": None for q in qs}
    return {f"p{round(100 * q):02d}": float(v) for q, v in zip(qs, np.quantile(x, qs))}


def _below(x, steps=COST_STEPS):
    x = np.asarray(x, dtype=float)
    return {f"below_{s:g}_usd_pct": (float(100 * (x < s).mean()) if x.size else None) for s in steps}


def _pct(a, b):
    return float(100 * a / b) if b else None


def _repeat_claim_lock(w, f, t, fe, tau):
    """Fee kept when an account may claim the exemption once per `tau` seconds in a family (trades in time order)."""
    order = np.lexsort((t, f, w))
    keep = np.zeros(len(w), dtype=bool)
    lw = lf = None
    lt = -math.inf
    ws, fs, tsl = w[order].tolist(), f[order].tolist(), t[order].tolist()
    kl = [False] * len(ws)
    for i in range(len(ws)):
        if ws[i] != lw or fs[i] != lf:
            lw, lf, lt = ws[i], fs[i], -math.inf
        if tsl[i] - lt >= tau:
            kl[i] = True; lt = tsl[i]
    keep[order] = kl
    return keep


def abuse_test(con, platform_fees: float, ref: dict | None = None, alpha: float = ALPHA, high=HIGH, low=LOW,
               min_cand=MIN_CAND, stale=STALE, return_arrays: bool = False, round_gaps: bool = False) -> dict:
    """Run the test over table C (`correction.build_canonical`). `ref` is the output of
    `correction.corrective_trade_fees` on the same table; when given, the pass must reproduce its counts and sums,
    and `reconciles` is False otherwise. `platform_fees` only scales results into shares of the platform's fees."""
    ncand = dict(con.execute("SELECT fid, count(DISTINCT tid) FROM C GROUP BY fid").fetchall())
    a = con.execute("""SELECT fid, tid, wid, ts, price, usdc, shares, coalesce(fee, 0) fee, is_buy, block_number,
           evt_index, (CASE WHEN is_buy THEN -usdc ELSE usdc END)
             + (CASE WHEN is_buy THEN shares ELSE -shares END) * coalesce(yes_won, 0) AS pnl
         FROM C ORDER BY fid, block_number, evt_index""").fetchnumpy()
    fid = np.asarray(a["fid"]).astype(np.int64); tid = np.asarray(a["tid"]).astype(np.int64)
    wid = np.asarray(a["wid"]).astype(np.int64); ts = np.asarray(a["ts"]).astype(np.int64)
    price = np.asarray(a["price"]).astype(np.float64); usdc = np.asarray(a["usdc"]).astype(np.float64)
    shares = np.asarray(a["shares"]).astype(np.float64); fee = np.asarray(a["fee"]).astype(np.float64)
    is_buy = np.asarray(a["is_buy"]).astype(bool); pnl = np.asarray(a["pnl"]).astype(np.float64)
    blk = np.asarray(a["block_number"]).astype(np.int64); evt = np.asarray(a["evt_index"]).astype(np.int64)
    del a
    N = len(fid); nw = int(wid.max()) + 1 if N else 0
    L = _run_state_loop(fid, tid, wid, ts, price, fee, ncand, nw, high, low, min_cand, stale, alpha, rnd=round_gaps)
    Sb, Sa, ep, opener, exempt = L["Sb"], L["Sa"], L["ep"], L["opener"], L["exempt"]
    ok, ck = L["ep_open"], L["ep_close"]
    n_open = len(ok)
    is_closer = L["ep_wins"] > 0

    scored = ~np.isnan(L["mag"])
    gap_change = -L["mag"]                                        # > 0: the trade widens the gap
    with np.errstate(invalid="ignore"):
        widen = scored & (gap_change > 0); narrow = scored & (gap_change < 0)
        from_sums = np.abs(Sa - 1) - np.abs(Sb - 1)               # the same quantity from the stored sums
    sums_match = bool(np.array_equal(scored, ~np.isnan(Sb) & ~np.isnan(Sa)) and (
        np.nanmax(np.abs(from_sums[scored] - gap_change[scored]), initial=0.0) < (2e-9 if round_gaps else 1e-15)))
    car = np.where(is_buy, usdc, shares - usdc)                   # most the trade can lose, before its fee
    cost = car + fee
    span_days = float((ts.max() - ts.min()) / 86400) if N else float("nan")
    fam_fee_total = float(fee.sum())

    res = {"inputs": {"platform_fees": float(platform_fees), "alpha": alpha, "high": high, "low": low,
                      "gaps_rounded_to_1e-9": bool(round_gaps),
                      "min_cand": min_cand, "stale_s": stale, "span_days": span_days},
           "all_negrisk_taker_trades": {"n": int(N), "usdc": float(usdc.sum()), "fee": fam_fee_total,
                                        "families": int(len(np.unique(fid))),
                                        "fee_pct_of_platform_fees": _pct(fam_fee_total, platform_fees)}}

    # --- the pass must be the pass of the cost replay ---------------------------------------------------------
    base_fee = float(fee[exempt].sum())
    mine = {"trades": N, "volume": float(usdc.sum()), "fees": fam_fee_total, "pnl": float(pnl.sum()),
            "scored_trades": L["n_scored"], "corrective_trades": L["n_corr"], "anti_corrective_trades": L["n_anti"],
            "episodes_closed": L["n_ep"], "episode_closers": int(is_closer.sum()),
            "exempt_trades": int(exempt.sum()), "exempt_volume": float(usdc[exempt].sum()),
            "exempt_fees": base_fee, "exempt_pnl": float(pnl[exempt].sum()),
            "anti_corrective_fees": float(fee[widen].sum())}
    internal = {"scored": int(scored.sum()) == L["n_scored"], "narrowing": int(narrow.sum()) == L["n_corr"],
                "widening": int(widen.sum()) == L["n_anti"], "closed": int((ck >= 0).sum()) == L["n_ep"],
                "openers": int(opener.sum()) == n_open, "gap_change_matches_the_stored_sums": sums_match,
                "capital_at_risk_not_negative": bool(car.min() >= -1e-6) if N else True,
                "exempt_within_narrowing_in_episode": bool(np.all(narrow[exempt] & (ep[exempt] >= 0)))}
    res["internal_consistency"] = internal
    recon_ok = all(internal.values())
    if ref is not None:
        r_ep, r_all, r_anti = ref["rules"]["episode"], ref["all_negrisk_taker_trades"], ref["anti_corrective"]
        theirs = {"trades": r_all["n"], "volume": r_all["usdc"], "fees": r_all["fee"], "pnl": r_all["pnl"],
                  "scored_trades": ref["scored_trades"], "corrective_trades": ref["rules"]["any"]["n"],
                  "anti_corrective_trades": r_anti["n"], "episodes_closed": ref["episodes"],
                  "episode_closers": ref["n_episode_closers"], "exempt_trades": r_ep["n"],
                  "exempt_volume": r_ep["usdc"], "exempt_fees": r_ep["fee"], "exempt_pnl": r_ep["pnl_before_fees"],
                  "anti_corrective_fees": r_anti["fee"]}
        res["reconciliation"] = {k: {"this_run": float(mine[k]), "reference": float(theirs[k])} for k in theirs}
        recon_ok = recon_ok and all(abs(mine[k] - theirs[k]) <= 1e-6 * max(1.0, abs(theirs[k])) for k in theirs)
    res["reconciles"] = bool(recon_ok)
    res["totals"] = mine

    def money(mask):
        """Realised outcome of a set of trades for the traders who made them, before fees."""
        u = float(usdc[mask].sum())
        has_next = mask & ~np.isnan(L["nextp"])
        rev = np.where(is_buy[has_next], price[has_next] - L["nextp"][has_next],
                       L["nextp"][has_next] - price[has_next]) * shares[has_next]
        return {"n": int(mask.sum()), "volume": u, "capital_at_risk": float(car[mask].sum()),
                "fees_paid": float(fee[mask].sum()),
                "profit_to_resolution": float(pnl[mask].sum()),
                "profit_to_resolution_pct_of_volume": _pct(float(pnl[mask].sum()), u),
                "loss_against_next_trade_in_token": float(rev.sum()),
                "loss_against_next_trade_pct_of_volume": _pct(float(rev.sum()), float(usdc[has_next].sum())),
                "n_with_next_trade": int(has_next.sum())}

    # --- the trades that opened the recorded episodes -------------------------------------------------------
    o_cost = cost[ok]
    o_scored = scored[ok]
    F_e = np.bincount(ep[exempt], weights=fee[exempt], minlength=n_open) if n_open else np.zeros(0)
    n_e = np.bincount(ep[exempt], minlength=n_open) if n_open else np.zeros(0)
    dur = np.where(ck >= 0, ts[np.where(ck >= 0, ck, 0)] - ts[ok], np.inf) if n_open else np.zeros(0)
    res["openings"] = {
        "n": int(n_open), "closed": int((ck >= 0).sum()), "never_closed": int((ck < 0).sum()),
        "opened_while_sum_undefined_before": int((~o_scored).sum()),
        "families_with_an_opening": int(len(np.unique(fid[ok]))),
        "per_day": float(n_open / span_days) if span_days else None,
        "volume_usd": _q(usdc[ok]), "capital_at_risk_plus_fee_usd": _q(o_cost), **_below(o_cost),
        "gap_added_by_the_opening_trade": _q(gap_change[ok][o_scored]),
        "gap_before_the_opening_trade": _q(np.abs(Sb[ok][o_scored] - 1)),
        "all": money(opener), "at_risk_below_5_usd": money(opener & (cost < 5.0)),
        "fees_waived_per_episode_usd": _q(F_e), "episodes_with_a_waiver": int((n_e > 0).sum())}

    # --- what a gap costs to open against what it unlocks -----------------------------------------------------
    lev = {"fees_waived_total": float(F_e.sum()), "opening_capital_at_risk_plus_fee_total": float(o_cost.sum()),
           "by_cost_of_the_opening_trade": {}}
    lo = -math.inf
    for s in COST_STEPS + (math.inf,):
        m = (o_cost >= lo) & (o_cost < s)
        label = (f"below_{s:g}_usd" if lo == -math.inf else f"{lo:g}_usd_or_more" if s == math.inf
                 else f"{lo:g}_to_{s:g}_usd")
        lev["by_cost_of_the_opening_trade"][label] = {
            "episodes": int(m.sum()), "opening_cost": float(o_cost[m].sum()), "fees_waived": float(F_e[m].sum()),
            "fees_waived_pct_of_total": _pct(float(F_e[m].sum()), float(F_e.sum()))}
        lo = s
    m = F_e > o_cost
    lev["episodes_waiving_more_than_the_opening_cost"] = {
        "episodes": int(m.sum()), "pct_of_episodes": _pct(int(m.sum()), n_open),
        "opening_cost": float(o_cost[m].sum()), "fees_waived": float(F_e[m].sum()),
        "fees_waived_pct_of_total": _pct(float(F_e[m].sum()), float(F_e.sum()))}
    xi = np.flatnonzero(exempt)
    xw, xf, xt, xfe, xe = wid[xi], fid[xi], ts[xi], fee[xi], ep[xi]
    x_open_t, x_open_w = ts[ok][xe], wid[ok][xe]
    x_dt = xt - x_open_t
    same = xw == x_open_w
    lev["waived_to_the_account_that_opened_the_gap"] = {
        "trades": int(same.sum()), "fees": float(xfe[same].sum()), "pct_of_total": _pct(float(xfe[same].sum()), base_fee),
        "fees_within_60s": float(xfe[same & (x_dt <= 60)].sum()),
        "fees_within_600s": float(xfe[same & (x_dt <= 600)].sum())}
    if len(x_dt):
        order = np.argsort(x_dt, kind="stable")
        cw = np.cumsum(xfe[order]) / max(base_fee, 1e-300)
        pos = np.searchsorted(cw, QS).clip(0, len(order) - 1)
        lev["seconds_from_opening_to_exempt_trade_fee_weighted"] = {
            f"p{round(100 * q):02d}": float(v) for q, v in zip(QS, x_dt[order][pos])}
    res["leverage"] = lev

    # --- how far the exempt trades narrow the gap -----------------------------------------------------------
    xm = L["mag"][xi]
    xu = usdc[xi]
    by_size = {}
    lo = 0.0
    for s in NARROW_STEPS + (math.inf,):
        m = (xm > lo) & (xm <= s) if lo else (xm <= s)
        label = f"up_to_{s:g}" if not lo else (f"above_{lo:g}" if s == math.inf else f"{lo:g}_to_{s:g}")
        by_size[label] = {"trades": int(m.sum()), "volume": float(xu[m].sum()), "fees_waived": float(xfe[m].sum()),
                          "fees_waived_pct_of_total": _pct(float(xfe[m].sum()), base_fee)}
        lo = s
    res["waived_by_size_of_the_narrowing"] = by_size

    # --- single trades that widen the gap -----------------------------------------------------------------------
    fam_fee = np.bincount(fid, weights=fee)
    jumps = {}
    for x in JUMP_STEPS:
        m = widen & (gap_change >= x)
        small = m & (cost < 5.0)
        cnt = np.bincount(fid[small], minlength=len(fam_fee))
        jumps[f"widens_by_{x:g}_or_more"] = {
            "n": int(m.sum()), "capital_at_risk_plus_fee_usd": _q(cost[m]), **_below(cost[m]),
            "at_risk_below_5_usd": {
                **money(small), "per_day": float(small.sum() / span_days) if span_days else None,
                "accounts": int(len(np.unique(wid[small]))), "families": int((cnt > 0).sum()),
                "families_pct_of_scored_families": _pct(int((cnt > 0).sum()), int(len(np.unique(fid[scored])))),
                "family_fees_in_families_with_1_or_more_pct": _pct(float(fam_fee[cnt >= 1].sum()), fam_fee_total),
                "family_fees_in_families_with_10_or_more_pct": _pct(float(fam_fee[cnt >= 10].sum()), fam_fee_total),
                "family_fees_in_families_with_100_or_more_pct": _pct(float(fam_fee[cnt >= 100].sum()), fam_fee_total)}}
    res["single_trade_gap_moves"] = jumps
    cnt5 = np.bincount(fid[widen & (gap_change >= 0.05) & (cost < 5.0)], minlength=len(fam_fee))

    # --- fees a trader who opened gaps on purpose could have had waived ---------------------------------------
    def exposure(mask):
        out = {}
        for c in FEE_STEPS:
            m = mask & (fee > c)
            out[f"fee_above_{c:g}_usd"] = {
                "fees_in_families_with_1_or_more_small_5c_moves": float(fee[m & (cnt5[fid] >= 1)].sum()),
                "fees_in_families_with_10_or_more_small_5c_moves": float(fee[m & (cnt5[fid] >= 10)].sum()),
                "pct_of_platform_fees_in_families_with_1_or_more": _pct(float(fee[m & (cnt5[fid] >= 1)].sum()), platform_fees),
                "pct_of_platform_fees_in_families_with_10_or_more": _pct(float(fee[m & (cnt5[fid] >= 10)].sum()), platform_fees),
                "trades": int(m.sum()), "accounts": int(len(np.unique(wid[m]))), "fees": float(fee[m].sum()),
                "fees_net_of_that_cost": float((fee[m] - c).sum()),
                "pct_of_platform_fees": _pct(float(fee[m].sum()), platform_fees),
                "pct_of_family_fees": _pct(float(fee[m].sum()), fam_fee_total)}
        return out
    res["exposure"] = {
        "note": "fees of trades the rule does not exempt, by the size of the fee; a trade is exposed if its fee "
                "exceeds what opening a gap costs. Assumes a gap can be opened before any trade at that cost; the "
                "record cannot confirm this trade by trade because the order book is not on-chain.",
        "not_exempt_with_sum_defined": exposure(scored & ~exempt),
        "not_exempt_all_family_trades": exposure(~exempt),
        "cost_reference_points_usd": {"opening_trade": _q(o_cost),
                                      "trade_widening_by_5c_or_more": _q(cost[widen & (gap_change >= 0.05)])}}

    # --- guards tied to the account or to time ----------------------------------------------------------------
    x_corr = is_closer[xw]
    corr_base = float(xfe[x_corr].sum())

    def kept(keep_fee):
        k = float(keep_fee.sum()); kc = float(keep_fee[x_corr].sum())
        return {"fees_waived": k, "pct_of_plain_exemption": _pct(k, base_fee), "share_to_correctors_pct": _pct(kc, k),
                "pct_of_correctors_waiver_kept": _pct(kc, corr_base), "pct_of_platform_fees": _pct(k, platform_fees)}
    guards = {"plain_exemption": {**kept(xfe), "accounts": int(len(np.unique(xw))),
                                  "correctors": int(is_closer.sum())}}
    day = xt // 86400
    g = pd.DataFrame({"w": xw, "d": day, "fe": xfe}).groupby(["w", "d"], sort=False).fe.sum().reset_index()
    g["c"] = is_closer[g.w.to_numpy()]
    for c in (1.0, 10.0, 100.0, 1000.0):
        capped = np.minimum(g.fe.to_numpy(), c)
        k, kc = float(capped.sum()), float(capped[g.c.to_numpy()].sum())
        guards[f"cap_{c:g}_usd_per_account_per_day"] = {
            "fees_waived": k, "pct_of_plain_exemption": _pct(k, base_fee), "share_to_correctors_pct": _pct(kc, k),
            "pct_of_correctors_waiver_kept": _pct(kc, corr_base), "pct_of_platform_fees": _pct(k, platform_fees),
            "account_days_at_the_cap": int((g.fe.to_numpy() > c).sum())}
    for tau in (60, 600, 3600):
        keep = _repeat_claim_lock(xw, xf, xt, xfe, tau)
        guards[f"one_claim_per_account_family_per_{tau}s"] = kept(np.where(keep, xfe, 0.0))
    for tau in (10, 60, 600, 3600):
        guards[f"gap_open_for_at_least_{tau}s"] = {
            **kept(np.where(x_dt >= tau, xfe, 0.0)),
            "episodes_opened_below_5_usd_still_open_pct": _pct(int(((o_cost < 5.0) & (dur >= tau)).sum()),
                                                               int((o_cost < 5.0).sum()))}
    guards["no_exemption_for_the_opening_account"] = kept(np.where(~same, xfe, 0.0))
    res["guards"] = guards

    # --- waiver limited by the fees of the trades that widened the gap ----------------------------------------
    in_ep_widen = widen & (ep >= 0)
    budget_src = {"A": widen, "B": in_ep_widen | opener}
    fam_n = len(fam_fee)
    bud = {}
    for name, w_arr in (("A", L["wA"]), ("B", L["wB"])):
        wx = w_arr[xi]
        k = kept(wx)
        s_ = np.sort(np.bincount(xw, weights=wx, minlength=nw))[::-1]
        src = float(fee[budget_src[name]].sum())
        fam_w = np.bincount(fid, weights=w_arr, minlength=fam_n)
        fam_b = alpha * np.bincount(fid[budget_src[name]], weights=fee[budget_src[name]], minlength=fam_n)
        bud[name] = {
            **k, "accounts": int((np.bincount(xw, weights=wx, minlength=nw) > 0).sum()),
            "exempt_trades_waived_in_full": int(((wx >= xfe - 1e-12) & (xfe > 0)).sum()),
            "exempt_trades_waived_in_part": int(((wx > 0) & (wx < xfe - 1e-12)).sum()),
            "exempt_trades_with_a_fee": int((xfe > 0).sum()),
            "top10_pct": _pct(float(s_[:10].sum()), k["fees_waived"]),
            "top100_pct": _pct(float(s_[:100].sum()), k["fees_waived"]),
            "fees_of_the_trades_that_fund_it": src,
            "most_it_can_ever_waive": alpha * src,
            "most_it_can_ever_waive_pct_of_platform_fees": _pct(alpha * src, platform_fees),
            "never_exceeds_budget_in_any_family": bool(np.all(fam_w <= fam_b + 1e-6))}
    bud["A"]["rule"] = ("fees waived are limited to alpha times the fees of the trades that widened the gap on the "
                        "same side of 1 since the sum was last within LOW")
    bud["B"]["rule"] = ("fees waived are limited to alpha times the fees of the trade that opened the episode and of "
                        "the trades that widened the gap while it was open")
    bud["alpha"] = alpha
    bud["plain_exemption_most_it_can_ever_waive_pct_of_platform_fees"] = _pct(fam_fee_total, platform_fees)
    res["budget_variants"] = bud

    # --- recorded cases, for inspection ---------------------------------------------------------------------------
    cand = np.flatnonzero((o_cost < 5.0) & (F_e > 0))
    top = cand[np.argsort(F_e[cand])[::-1][:10]]
    res["examples_cheap_opening_large_waiver"] = [
        {"opening_block": int(blk[ok[e]]), "opening_log_index": int(evt[ok[e]]), "opening_volume": float(usdc[ok[e]]),
         "opening_price": float(price[ok[e]]), "opening_is_buy": bool(is_buy[ok[e]]),
         "opening_at_risk_plus_fee": float(o_cost[e]),
         "sum_before": (None if np.isnan(Sb[ok[e]]) else float(Sb[ok[e]])), "sum_after": float(Sa[ok[e]]),
         "exempt_trades": int(n_e[e]), "fees_waived": float(F_e[e]),
         "seconds_open": (None if not np.isfinite(dur[e]) else float(dur[e]))} for e in top]
    if return_arrays:
        res["_arrays"] = {"fid": fid, "tid": tid, "wid": wid, "ts": ts, "price": price, "fee": fee, "blk": blk,
                          "evt": evt, "ncand": ncand, **{k: L[k] for k in ("Sb", "Sa", "ep", "opener", "exempt")}}
    return res


def recompute_sums(fid, tid, ts, price, ncand, fams, min_cand=MIN_CAND, stale=STALE):
    """Price sums before and after every trade of the families in `fams`, by forward-filling a trades x tokens
    table. Independent of `_run_state_loop`; used to check its `Sb` and `Sa`. Returns (row index, Sb, Sa)."""
    idx_all, sb_all, sa_all = [], [], []
    for f in fams:
        lo, hi = np.searchsorted(fid, f, "left"), np.searchsorted(fid, f, "right")
        n = hi - lo
        if n == 0:
            continue
        idx = np.arange(lo, hi)
        if ncand[int(f)] < min_cand:
            idx_all.append(idx); sb_all.append(np.full(n, np.nan)); sa_all.append(np.full(n, np.nan))
            continue
        toks, col = np.unique(tid[lo:hi], return_inverse=True)
        P = np.full((n, len(toks)), np.nan); T = np.full((n, len(toks)), np.nan)
        P[np.arange(n), col] = price[lo:hi]; T[np.arange(n), col] = ts[lo:hi]
        P = pd.DataFrame(P).ffill().to_numpy(); T = pd.DataFrame(T).ffill().to_numpy()
        now = ts[lo:hi].astype(float)[:, None]
        full = ~np.isnan(P).any(axis=1) & (len(toks) == ncand[int(f)])
        fresh_a = np.nan_to_num(now - T, nan=np.inf).max(axis=1) <= stale
        sa = np.where(full & fresh_a, np.nansum(P, axis=1), np.nan)
        Pb = np.vstack([np.full((1, len(toks)), np.nan), P[:-1]]); Tb = np.vstack([np.full((1, len(toks)), np.nan), T[:-1]])
        full_b = ~np.isnan(Pb).any(axis=1) & (len(toks) == ncand[int(f)])
        fresh_b = np.nan_to_num(now - Tb, nan=np.inf).max(axis=1) <= stale
        sb = np.where(full_b & fresh_b, np.nansum(Pb, axis=1), np.nan)
        idx_all.append(idx); sb_all.append(sb); sa_all.append(sa)
    if not idx_all:
        return np.zeros(0, dtype=np.int64), np.zeros(0), np.zeros(0)
    return np.concatenate(idx_all), np.concatenate(sb_all), np.concatenate(sa_all)


def recompute_flags(sb, sa, high=HIGH, low=LOW, rnd=False):
    """Opening and exempt trades of one family from its price sums alone, written from the definition of an
    episode. Independent of `_run_state_loop`; used to check its `opener` and `exempt`."""
    in_ep = False
    opener = np.zeros(len(sa), dtype=bool); exempt = np.zeros(len(sa), dtype=bool)
    for k, (b, a) in enumerate(zip(sb.tolist(), sa.tolist())):
        if a != a:                                   # sum undefined after the trade: nothing changes
            continue
        gap_after = round(abs(a - 1), 9) if rnd else abs(a - 1)
        if not in_ep and gap_after > high:
            in_ep = True; opener[k] = True
        if b != b:                                   # sum undefined before the trade: it cannot narrow a gap
            continue
        if in_ep:
            gap_before = round(abs(b - 1), 9) if rnd else abs(b - 1)
            if (round(gap_before - gap_after, 9) if rnd else gap_before - gap_after) > 0:
                exempt[k] = True
            if gap_after < low:
                in_ep = False
    return opener, exempt
