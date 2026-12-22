"""Behavioural tests on account-level trade histories.

Three questions are put to the complete record of fills in binary markets:

  * do accounts sell positions in gain more readily than positions in loss, and do they add to losing
    positions (`panel`);
  * does an account bet again sooner, more, or differently after a bet of its own has won (`events`);
  * in the 5- and 15-minute up-or-down rounds, does the side of a bet follow the results of the previous
    rounds (`rounds`).

Each is answered separately for accounts operated by hand and for automated ones. `classify` assigns the
class from behaviour on the account's own orders only, and `classes` checks the result against evidence the
rule does not use.

Two records are supported: the public archive of the first exchange (`records.v1_*`) and the on-chain tape
of the exchange contracts used after the migration of 28 April 2026 (`records.v2_*`). Both are brought to
the same trade table, one row per account, market, second, role and direction, with every quantity expressed
as exposure to the first outcome of the market. Accounts are processed in `N_CLASSES` groups by a hash of
the address so that each group fits in memory; `pipeline` runs the steps of a group and the tests.

Nothing here labels an account as anything but "automated", "hand-operated", "occasional" or
"unclassified", and the labels are statements about observed order timing, not about intent.
"""
from __future__ import annotations

import duckdb

N_CLASSES = 20                      # groups of accounts: hash(address) % N_CLASSES
HALF_SAMPLE_CLASSES = 4             # groups for which signals are also computed on even and odd weeks
CLASS_NAMES = ("human", "automated", "occasional", "unclassified")
DAY = 86400
# Sums of floating-point amounts come out of the engine with last digits that change from run to run (rows
# are added in the order the threads deliver them). A comparison with a threshold is therefore made on the
# value rounded to the precision of the data: share and dollar amounts have six decimals on the chain,
# and a mean price is rounded to nine. Without it, a position of exactly half a share, or a bet paid
# exactly 0.15, falls on either side of its threshold by chance.
AMOUNT_DECIMALS = 6
PRICE_DECIMALS = 9

# SQL that maps the class label of an account table `a` to its integer code (the order of CLASS_NAMES)
CLASS_CODE_SQL = ("(CASE a.cls WHEN 'human' THEN 0 WHEN 'automated' THEN 1 WHEN 'occasional' THEN 2 "
                  "ELSE 3 END)::TINYINT")

# payoff of the first outcome of a market table row: 1, 0, or NULL when the market is not marked as resolved
# (a missing status counts as not resolved, also when the record names a winner)
PAYOFF1_SQL = """CASE WHEN status IS DISTINCT FROM 'resolved' OR win_lab IS NULL THEN NULL WHEN win_lab=lab1 THEN 1
         WHEN win_lab=lab2 THEN 0 WHEN lab1 IS NULL AND lab2 IS NOT NULL THEN 1
         WHEN lab2 IS NULL AND lab1 IS NOT NULL THEN 0 END"""


def sql_path(p) -> str:
    """A path as it is written inside a DuckDB statement (forward slashes, quotes doubled)."""
    return str(p).replace("'", "''")


def connect(database=":memory:", *, memory_limit: str | None = None, threads: int | None = None,
            temp_directory=None, max_temp_gb: int | None = None,
            keep_order: bool = True) -> duckdb.DuckDBPyConnection:
    """The DuckDB connection every step of this package works on.

    Join filter pushdown is switched off on all of them. With it on, DuckDB 1.5.2 running a query on
    several threads returns, now and then, none or only a part of the rows of a join of Parquet scans:
    the range of keys that a hash join hands to the scan on its other side is sometimes taken before the
    join has seen all of its input. Nothing is raised. On a machine whose processors were shared by four
    times as many busy threads, the bet table of `events.build` came back empty or incomplete in about
    one run in eight; with this pass off, or with one thread, it was complete in 4,400 runs out of 4,400.

    keep_order=False lets the engine write rows in any order, which saves memory on large COPY
    statements; every reader of such a file sorts or groups."""
    con = duckdb.connect(str(database))
    con.execute("SET disabled_optimizers='join_filter_pushdown'")
    if memory_limit:
        con.execute(f"SET memory_limit='{memory_limit}'")
    if threads:
        con.execute(f"SET threads={int(threads)}")
    if not keep_order:
        con.execute("SET preserve_insertion_order=false")
    if temp_directory:
        con.execute(f"SET temp_directory='{sql_path(temp_directory)}'")
    if max_temp_gb:
        con.execute(f"SET max_temp_directory_size='{int(max_temp_gb)}GB'")
    return con
