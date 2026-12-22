"""Account classes of a whole record, checked against evidence the classification rule does not use.

Nobody publishes who operates an account, so the rule of `classify` cannot be scored against a register.
`validate` sets it against five kinds of independent evidence:

  1. whole-dollar order amounts, which a person typing an amount produces far more often than a program;
  2. stability: the class obtained from even weeks against the class obtained from odd weeks;
  3. the kind of wallet (plain key, the venue's two proxy contracts), from on-chain contract code;
  4. accounts that did something impossible by hand (`classify.CERTAIN_SQL`), each kind tested against the
     rule with the related automation rule switched off, so that the test is not circular;
  5. accounts whose public profile says they are a bot, and a list of accounts publicly reported as bots or
     as people, when one is supplied.

Checks 3 and 5 need inputs that are not part of the record and are skipped when those are absent.
"""
from __future__ import annotations

import glob
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd

from . import connect, sql_path
from .classify import DAY_MAX_MIN, MIN_MAX_MIN, RULES, RUN_H_MIN, SEC3_MIN, classify

# length in bytes of the contract code at an address, for the wallet kinds of the venue
WALLET_KINDS = {0: "plain key", 45: "email-login proxy", 124: "Safe proxy",
                23: "key with delegated code"}
# a profile name that is not the address itself
_ADDRESS_NAME = re.compile(r"^0x[0-9a-fA-F]{40}(-\d+)?$")
_BOT_NAME = re.compile(r"(?:^|[^a-zA-Z])bot(?:[^a-zA-Z]|$)|[a-z0-9]Bot(?:[^a-z]|$)|BOT(?:[^A-Z]|$)"
                       r"|bot\d*$")
_BOT_BIO = re.compile(r"\bbot\b|automated|algorithmic|auto-?trad|market[- ]mak|\bhft\b|ai agent"
                      r"|trading agent", re.IGNORECASE)


def profiles_from_feeds(raw_dir, out_json) -> int:
    """Names and self-descriptions of accounts seen in the locally stored public trade and holder feeds
    (`raw_dir`/data_api/{trades,holders}/*.jsonl), as {address: {name, pseudo, bio}}."""
    acc: dict = {}

    def add(w, name, pseudo, bio):
        if not w:
            return
        a = acc.setdefault(w.lower(), {"name": set(), "pseudo": set(), "bio": set()})
        for key, val in (("name", name), ("pseudo", pseudo), ("bio", bio)):
            if val:
                a[key].add(str(val))

    for f in sorted(glob.glob(f"{raw_dir}/data_api/trades/*.jsonl")):
        with open(f) as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if isinstance(o, list):
                    rows = o
                elif isinstance(o, dict) and isinstance(o.get("response"), list):
                    rows = o["response"]
                else:
                    rows = [o]
                for r in rows:
                    if isinstance(r, dict):
                        add(r.get("proxyWallet"), r.get("name"), r.get("pseudonym"), r.get("bio"))
    for f in sorted(glob.glob(f"{raw_dir}/data_api/holders/*.jsonl")):
        with open(f) as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(o, dict):
                    continue
                for tok in (o.get("response") or []):
                    for h in (tok.get("holders") or []):
                        add(h.get("proxyWallet"), h.get("name"), h.get("pseudonym"), h.get("bio"))
    with open(out_json, "w") as fh:
        json.dump({w: {k: sorted(v) for k, v in a.items()} for w, a in acc.items()}, fh)
    print("accounts with a stored profile:", len(acc))
    return len(acc)


def validate(record_dir, out_json, named=None, profiles=None, codes=None, addr_sample=None) -> dict:
    """Class sizes and the five checks; prints the tables and writes `out_json`.

    named: JSON list of {wallet, name, group, tier} of publicly reported accounts. profiles: JSON of
    `profiles_from_feeds`. codes, addr_sample: parquet tables (wallet, code_len) and (wallet) of a random
    sample of addresses with their on-chain contract code."""
    f = sql_path(record_dir)
    con = connect(memory_limit="4GB", threads=6)
    n_cls = len(glob.glob(f"{record_dir}/c*/DONE"))
    a = con.sql(f"""SELECT a.*, x.sec3, x.sec2, x.sec_max, x.run_h, x.day_max, x.min_max
                   FROM read_parquet('{f}/c*/acct.parquet') a
                   LEFT JOIN read_parquet('{f}/c*/anchors.parquet') x USING(wallet)""").df()
    res = {"classes_done": n_cls, "accounts": len(a)}
    with pd.option_context("display.width", 250, "display.max_columns", 30):
        print(f"account classes finished: {n_cls} of 20; accounts {len(a):,}; "
              f"fills (both sides) {int(a.fills.sum()):,}")
        t = a.groupby("cls").agg(n=("wallet", "size"), fills=("fills", "sum"),
                                 med_fills=("fills", "median"), med_orders=("n_tk", "median"))
        t["acc_share"] = (t.n / t.n.sum()).round(4)
        t["fill_share"] = (t.fills / t.fills.sum()).round(4)
        print(t.to_string())
        res["classes"] = t.reset_index().to_dict("records")
        au = a[a.cls == "automated"]
        print("rules met by automated accounts:", au[list(RULES)].sum().to_dict())

        # (1) whole-dollar amounts
        g = a[a.n_round_base >= 20]
        w = g.groupby("cls").round_usd.describe()[["count", "25%", "50%", "75%"]].round(3)
        print("\n(1) share of own orders with a whole-dollar amount, accounts with 20+ sized orders:")
        print(w.to_string())
        res["whole_dollar"] = w.reset_index().to_dict("records")

        # (2) even against odd weeks
        if glob.glob(f"{record_dir}/c*/sig_even.parquet"):
            e = con.sql(f"SELECT * FROM read_parquet('{f}/c*/sig_even.parquet')").df()
            o = con.sql(f"SELECT * FROM read_parquet('{f}/c*/sig_odd.parquet')").df()
            e["c0"] = classify(e).cls.values
            o["c1"] = classify(o).cls.values
            m = e[["wallet", "c0"]].merge(o[["wallet", "c1"]], on="wallet")
            del e, o
            mm = m[m.c0.isin(["human", "automated"]) & m.c1.isin(["human", "automated"])]
            print(f"\n(2) even and odd weeks: accounts trading in both halves {len(m):,}; "
                  f"labelled hand-operated or automated in both {len(mm):,}; "
                  f"same label {(mm.c0 == mm.c1).mean():.4f}")
            print(pd.crosstab(m.c0, m.c1, normalize="index").round(3).to_string())
            res["split_half"] = {
                "both": len(m), "labelled_both": len(mm),
                "agree": float((mm.c0 == mm.c1).mean()),
                "table": pd.crosstab(m.c0, m.c1, normalize="index").round(4).to_dict()}
        else:
            print("\n(2) even and odd weeks: no half-sample signals in this record; skipped")

        # (3) wallet kind, for a random sample of addresses with known contract code
        if codes and addr_sample and Path(codes).exists() and Path(addr_sample).exists():
            k = con.sql(f"""SELECT lower(c.wallet) wallet, c.code_len FROM '{sql_path(codes)}' c
                           JOIN (SELECT DISTINCT lower(wallet) wallet FROM '{sql_path(addr_sample)}') s
                           ON lower(c.wallet)=s.wallet""").df()
            s = a.merge(k, on="wallet")
            s["kind"] = np.select([s.code_len == n for n in WALLET_KINDS],
                                  list(WALLET_KINDS.values()), "other")
            al = s[s.cls != "occasional"]
            wk = al.groupby("kind").agg(
                n=("cls", "size"), automated=("cls", lambda x: (x == "automated").mean()),
                human=("cls", lambda x: (x == "human").mean())).round(3)
            print(f"\n(3) wallet kind, random accounts with known contract code ({len(s):,}); "
                  "share by class among accounts with enough own orders to judge:")
            print(wk.to_string())
            res["wallet_kind"] = wk.reset_index().to_dict("records")
        else:
            print("\n(3) wallet kind: no table of contract code supplied; skipped")

        # (4) behaviour impossible by hand; `related` are the rules that measure the same thing
        anch = {
            f"three markets in one second, {SEC3_MIN}+ times": (a.sec3 >= SEC3_MIN, ["a_speed"]),
            f"an own order in each of {RUN_H_MIN}+ consecutive hours": (a.run_h >= RUN_H_MIN,
                                                                        ["a_norest"]),
            f"{DAY_MAX_MIN:,}+ own orders in one day": (a.day_max >= DAY_MAX_MIN, ["a_volume"]),
            f"{MIN_MAX_MIN}+ own orders in one minute": (a.min_max >= MIN_MAX_MIN,
                                                         ["a_speed", "a_volume"])}
        res["sure"] = {}
        print("\n(4) accounts that did something a person cannot do by hand:")
        anyanch = np.zeros(len(a), bool)
        for nm, (msk, related) in anch.items():
            msk = msk.fillna(False).to_numpy()
            anyanch |= msk
            d = a[msk]
            other = [r for r in RULES if r not in related]
            cd = d.cls.value_counts(normalize=True).round(4).to_dict()
            print(f"  {nm:48s} n={len(d):,} | classified automated {cd.get('automated',0):.3f}, "
                  f"hand-operated {cd.get('human',0):.4f}, occasional {cd.get('occasional',0):.3f}, "
                  f"unclassified {cd.get('unclassified',0):.3f}"
                  f" | flagged by the OTHER rules only ({', '.join(other)}): "
                  f"{d[other].any(axis=1).mean():.3f}")
            res["sure"][nm] = {"n": len(d), "class": cd,
                               "flagged_by_other_rules": float(d[other].any(axis=1).mean()),
                               "fills_share": float(d.fills.sum() / a.fills.sum())}
        d = a[anyanch]
        cd = d.cls.value_counts(normalize=True).round(4).to_dict()
        print(f"  any of the four: n={len(d):,} ({len(d)/len(a):.4f} of accounts, "
              f"{d.fills.sum()/a.fills.sum():.3f} of fills) | "
              f"classified automated {cd.get('automated',0):.4f}, "
              f"hand-operated {cd.get('human',0):.4f}, occasional {cd.get('occasional',0):.4f}, "
              f"unclassified {cd.get('unclassified',0):.4f}")
        res["sure"]["any"] = {"n": len(d), "class": cd,
                              "fills_share": float(d.fills.sum() / a.fills.sum())}
        a["sure"] = anyanch
        x = a.groupby("cls").agg(n=("sure", "size"), sure=("sure", "mean")).round(4)
        print("  share of each class that is a sure case of automation:")
        print(x.to_string())
        res["sure_by_class"] = x.reset_index().to_dict("records")
        hs = a[(a.cls == "human") & a.sure]
        print(f"  hand-operated accounts that are sure cases: {len(hs):,}; "
              f"their median own orders {hs.n_tk.median():.0f}, "
              f"median share of fast cross-market orders {hs.fastx.median():.4f}, "
              f"median quietest-6-hours share {hs.quiet6.median():.4f}")

        # (5a) accounts whose public profile says they are a bot
        if profiles and Path(profiles).exists():
            with open(profiles) as fh:
                prof = json.load(fh)
            rows = []
            for wlt, pr in prof.items():
                names = [n for n in pr["name"] if not _ADDRESS_NAME.match(n)]
                byname = any(_BOT_NAME.search(n) for n in names)
                bybio = any(_BOT_BIO.search(b) for b in pr["bio"])
                rows.append((wlt, byname, bybio, (names[0] if names else "")))
            pf = pd.DataFrame(rows, columns=["wallet", "byname", "bybio", "name"]).merge(
                a[["wallet", "cls", "n_tk", "fills", "sure"]], on="wallet")
            pf["self"] = pf.byname | pf.bybio
            j = pf[pf.cls != "occasional"]
            print(f"\n(5a) accounts with a stored public profile and trades in this record: "
                  f"{len(pf):,}; with enough own orders to judge: {len(j):,}")
            for nm, msk in [("name or bio says bot / automated", j.self), ("bio says so", j.bybio),
                            ("no such mention", ~j.self)]:
                d = j[msk]
                print(f"  {nm:34s} n={len(d):,} | automated {(d.cls=='automated').mean():.3f}, "
                      f"hand-operated {(d.cls=='human').mean():.3f}, "
                      f"unclassified {(d.cls=='unclassified').mean():.3f} | "
                      f"sure case {d.sure.mean():.3f}")
                res.setdefault("self_described", {})[nm] = {
                    "n": len(d), "automated": float((d.cls == "automated").mean()),
                    "human": float((d.cls == "human").mean()), "sure": float(d.sure.mean())}
        else:
            print("\n(5a) public profiles: none supplied; skipped")

        # (5b) accounts publicly reported as bots or as people
        if named and Path(named).exists():
            with open(named) as fh:
                nl = pd.DataFrame(json.load(fh))
            nl["wallet"] = nl.wallet.str.lower()
            cols = ["wallet", "cls", "n_tk", "tk_days", "fills", "quiet6", "fastx", "tk_day_p90",
                    "round_usd", "sure"] + list(RULES)
            nj = nl.merge(a[cols], on="wallet", how="left")
            print(f"\n(5b) publicly reported accounts: {len(nl)} listed, {nj.cls.notna().sum()} "
                  "found in this record (finished classes only)")
            print(nj.sort_values(["group", "cls"]).drop(columns=["wallet"]).round(3).to_string())
            for grp, d in nj[nj.cls.notna()].groupby("group"):
                print(f"  {grp}: n={len(d)} |", d.cls.value_counts().to_dict(), "| sure cases",
                      int(d.sure.sum()))
            res["named"] = nj.drop(columns=["wallet"]).to_dict("records")
    con.close()
    with open(out_json, "w") as fh:
        json.dump(res, fh, indent=1, default=str)
    return res
