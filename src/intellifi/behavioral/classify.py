"""Account classes from behaviour signals, and the account table of one group.

The signals come from `signals.account_signals`. Timing signals use only the orders an account sent itself,
and no outcome (profit, selling of positions in gain or in loss) enters the rule.

An account is "automated" when it meets any one of four rules:

  round the clock  at least 100 own orders on at least 10 days, and at least 10% of them in the six
                   consecutive hours of the day in which the account is least active;
  fast             at least 50 own orders, and at least 5% of them within 2 seconds of an own order in a
                   different market;
  volume           200 or more own orders on the account's 90th-percentile active day;
  quoting          resting orders filled on both sides of a market on at least 30 market-days and on at
                   least half of the market-days with resting fills, with 5 or more markets on a busy day.

It is "human" (operated by hand) when it meets none of them and has at least 20 own orders on at least 5
days, a quiet six hours, almost no fast orders across markets, at most 50 orders on a busy day and little
two-sided resting activity. It is "occasional" when it is not automated and has fewer than 20 own orders
or fewer than 5 active days. The rest is "unclassified".

`CERTAIN_SQL` is the separate, stricter mark of behaviour that cannot be produced by hand
(`signals.anchors`); it is used to check the rule and to build the list of accounts with certain automation.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import PRICE_DECIMALS, connect, sql_path

RULES = ("a_norest", "a_speed", "a_volume", "a_quote")

# behaviour impossible by hand, on the columns of `signals.anchors` aliased x
SEC3_MIN, RUN_H_MIN, DAY_MAX_MIN, MIN_MAX_MIN = 20, 48, 3000, 30
CERTAIN_SQL = (f"(coalesce(x.sec3,0)>={SEC3_MIN} OR coalesce(x.run_h,0)>={RUN_H_MIN} "
               f"OR coalesce(x.day_max,0)>={DAY_MAX_MIN} OR coalesce(x.min_max,0)>={MIN_MAX_MIN})")


def classify(s: pd.DataFrame) -> pd.DataFrame:
    """Class and the four automation rules of every row of a signal table (same index as `s`)."""
    def f(c):
        return s[c].fillna(0).astype(float)

    def r(x):                     # shares and interpolated quantiles are compared after rounding
        return x.round(PRICE_DECIMALS)

    n_tk, tk_days = f("n_tk"), f("tk_days")
    quiet6, fastx, day_p90, breadth_p90 = (r(f(c)) for c in ("quiet6", "fastx", "tk_day_p90",
                                                               "mk_breadth_p90"))
    two_share = r((f("mk_two_mdays") / f("mk_mdays").replace(0, np.nan)).fillna(0))
    a_norest = (n_tk >= 100) & (tk_days >= 10) & (quiet6 >= 0.10)
    a_speed = (n_tk >= 50) & (fastx >= 0.05)
    a_volume = day_p90 >= 200
    a_quote = (f("mk_two_mdays") >= 30) & (two_share >= 0.5) & (breadth_p90 >= 5)
    auto = a_norest | a_speed | a_volume | a_quote
    human = ((~auto) & (n_tk >= 20) & (tk_days >= 5) & (quiet6 <= 0.02) & (fastx <= 0.01)
             & (day_p90 <= 50) & ((two_share < 0.25) | (f("mk_mdays") < 10)))
    occ = (~auto) & ((n_tk < 20) | (tk_days < 5))
    cls = np.where(auto, "automated",
                   np.where(human, "human", np.where(occ, "occasional", "unclassified")))
    return pd.DataFrame({"cls": cls, "a_norest": a_norest, "a_speed": a_speed,
                         "a_volume": a_volume, "a_quote": a_quote}, index=s.index)


def account_table(signals, out, k: int) -> dict:
    """Account table of group `k`: the signals, the class, and an integer id unique across groups.

    Ids are k * 10,000,000 + the rank of the address inside the group, so a group may hold up to ten
    million accounts."""
    s = connect().sql(
        f"SELECT *, TRUE AS main FROM '{sql_path(signals)}' ORDER BY wallet").df()
    if len(s) >= 10_000_000:
        raise ValueError(f"group {k} holds {len(s):,} accounts; ids would collide across groups")
    s = pd.concat([s, classify(s)], axis=1)
    s["wid"] = (k * 10_000_000 + np.arange(len(s))).astype(np.int32)
    s["k"] = np.int8(k)
    s.to_parquet(out)
    counts = s.cls.value_counts().to_dict()
    print(k, len(s), counts)
    return counts


def certain_list(record_dir, out=None) -> int:
    """Ids of the accounts with certain automation: classified automated and marked by `CERTAIN_SQL`."""
    f = sql_path(record_dir)
    out = out or f"{record_dir}/sure_wid.parquet"
    c = connect(memory_limit="1500MB", threads=2)
    c.execute(f"""COPY (SELECT a.wid FROM read_parquet('{f}/c*/acct.parquet') a
                 JOIN read_parquet('{f}/c*/anchors.parquet') x USING(wallet)
                 WHERE a.cls='automated' AND {CERTAIN_SQL})
                 TO '{sql_path(out)}' (FORMAT PARQUET)""")
    n = c.sql(f"SELECT count(*) FROM '{sql_path(out)}'").fetchone()[0]
    print("accounts with certain automation:", n)
    return n
