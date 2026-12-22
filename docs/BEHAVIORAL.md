# Behavioural tests on account-level trading

This part of the repository asks whether accounts on the venue trade the way the behavioural-finance
literature says individual investors do, and whether accounts operated by hand differ from automated ones.
It does so on two records of fills that are processed separately, so that every result on the first can be
checked on the second.

The code is in `src/intellifi/behavioral/`, the three stages are `scripts/68_behavioral_records.py`,
`scripts/69_behavioral_classes.py` and `scripts/70_behavioral_tests.py`, and the unit tests are in
`tests/test_behavioral.py`. This document gives the definitions the code implements and how to run it. It
reports no result.

## The two records

| Record | Source | Scope |
|---|---|---|
| `v1` | the public archive of binary markets, `data/external/polymarket_v1/daily_aligned` | every usable fill from 21 November 2022 to 28 April 2026 |
| `v2` | the fills on the two exchange contracts in use after 28 April 2026, `data/parquet/tape_v2` | binary markets that are not part of a multi-outcome group and did not trade in the first record |

A fill is usable when it has a price strictly between 0 and 1, a positive amount, a direction, and two
different accounts. The market tables, the daily prices and the trade tables are all built from the usable
fills. Each fill has a taking side and a resting side in the trade table, so the fills counted in a market
table are half the fill sides counted in the trade table of the same record.

Both records are reduced to one **trade table** with a row per account, market, second, role and direction.
The role is `T` when the account's own order took liquidity and `M` when its resting order was filled.
Quantities are exposure to the first outcome of the market: buying the second outcome at price `q` is
selling the first at `1 - q`. In the second record an on-chain match is stored as one row per resting order
plus one summary row for the taking order; only the resting-order rows are read, and log entries stored
twice are removed by transaction hash and log index.

Three properties of the first record shape the tests.

- **Fees taken in shares.** In markets that charge a taker fee the buyer receives fewer shares than the
  archive records. Positions in those markets are overstated, so the selling and adding tests leave those
  markets out (`fee_mk.parquet` lists them).
- **One absent day.** 30 September 2025 is missing from the archive. Positions in markets that traded on
  both sides of that day may be wrong from that day on, and those position-days are left out.
- **No order inside a second.** The archive does not say in which order the fills of one second happened.
  The last price of a market on a day is therefore defined as the median price of the fills of its last
  traded second. In the second record the order of the chain is known and the last price is the price of the
  last fill.

## Positions

For every account and market the trades are replayed in time order (`positions.replay`). Each trade is an
opening when the position was flat, an addition when it goes in the direction of the position, and a
reduction when it goes against it. A trade that crosses through flat is split into a reduction to flat and
an opening of the remainder. A position smaller than half a share counts as flat, and a position of exactly
half a share does not. The entry price of a
position is the quantity-weighted mean price of its purchases; reductions do not change it. After each
replay the final position of every account and market is compared with the plain sum of its signed trades,
and the run stops if they differ by more than one share.

## Classes of accounts

Nobody publishes who operates an account, so the classes come from behaviour (`signals`, `classify`). The
timing signals use only the orders an account sent itself, because a fill of a resting order happens when
somebody else acts. No outcome enters the rule: neither profit nor the selling of positions in gain or in
loss, which are what the tests measure.

An account is **automated** when it meets any one of four rules.

| Rule | Condition |
|---|---|
| round the clock | at least 100 own orders on at least 10 days, and at least 10% of them in the six consecutive hours of the day in which the account is least active |
| fast | at least 50 own orders, and at least 5% of them sent within 2 seconds of the account's previous own order, that one in a different market; the account's first order is not counted |
| volume | 200 or more own orders on the account's 90th-percentile active day |
| quoting | resting orders filled on both sides of a market on at least 30 market-days and on at least half of the market-days with resting fills, with 5 or more markets on a busy day |

It is **human**, meaning operated by hand, when it meets none of them and has at least 20 own orders on at
least 5 days, at most 2% of them in its quietest six hours, at most 1% fast orders across markets, at most
50 orders on a busy day, and little two-sided resting activity. It is **occasional** when it is not
automated and has fewer than 20 own orders or fewer than 5 active days. Every other account is
**unclassified**.

A separate, stricter mark identifies accounts that did something a person cannot do by hand
(`signals.anchors`): orders in three markets in the same second at least 20 times, an own order in each of
48 consecutive hours, 3,000 own orders in one day, or 30 in one minute. It is used in two ways. The
classification is checked against it, each kind of impossible behaviour against the rule with the related
automation rule switched off, so that the check is not circular. And the main test of each family is
repeated with "automated" restricted to these accounts; in the selling and adding test and in the round
test the other automated accounts then count as unclassified. The specification that absorbs the account
and the market-day-side at once, and the check of the clustering, are not repeated.

`classes.validate` reports four further checks: how often order amounts are whole dollars, which a person
typing an amount produces more often than a program; whether the class obtained from even weeks agrees
with the class obtained from odd weeks; the kind of wallet, from on-chain contract code; and accounts whose
public profile says they are a bot, with an optional list of publicly reported accounts.

## The three families of tests

**Selling positions in gain and adding to positions in loss** (`panel`). The unit is an account, a day and a
market such that the account sent an order of its own in any market that day, held at least one share in
this market at the start of the day, and the market's last price before that day was between 0.05 and 0.95
and at most 14 days old. A position is in gain when that price is above the entry price for the side held.
The outcome is whether the account reduced, or added to, the position during the day. Two comparisons are
made: among the positions of the same account on the same day, and among the accounts holding the same side
of the same market on the same day, which differ only in their entry price. A third specification absorbs
the account and the market-day-side at once. At most 200 days per account enter, chosen by a hash of the
address and the day.

**Behaviour after a bet has won or lost** (`events`). A bet is the first position an account takes in a
market, with the stake and price of its first hour. The event is a bet entered at a price between 0.15 and
0.85 in a market whose winner is known; the treatment is whether the side first taken won; the event time is
the market's last trade at a price between 0.05 and 0.95. Given the price paid, winning differs from its
expectation only by the outcome of the event, so the regressions control for the price paid and for the
account's record on bets settled before this one was placed. A second specification takes the change of
each outcome from the window before the bet to the window after it, and controls for the price paid only.
A market without the status "resolved" has no winner here, also when the record names one. Outcomes are
measured on the bets the account
opens in other markets afterwards: whether and how often it bets again, at what price, with what stake, and
in which category. Each outcome is also estimated on the windows before the event time and before the bet,
where the effect of winning must be zero. No account fixed effect is used, because it would tie the outcome
of a bet to the outcomes of the account's other bets.

**Streaks in the short rounds** (`rounds`). A round is a market on whether a price ends a window of 5 or 15
minutes above its start; the rounds of an asset and a length form a sequence. The streak before a round is
the run of identical results just before it, and it is undefined after a missing round or an unknown
result. A bet is the first trade of an account in a round, by its own order, after the window began. The
tests put the side of the bet on the last result, and then also on the round's opening price, measured on
the bets other accounts placed in its first ten seconds.

## Estimation

All estimates are linear regressions with cluster-robust covariance (`estimators`). Errors are clustered by
account, and by market or round as well where several accounts share one, with the two-way covariance of
Cameron, Gelbach and Miller. Fixed effects are absorbed by demeaning, and observations alone in their cell
are dropped. A two-way variance that comes out negative, which can happen with a handful of clusters, is
reported as zero. An estimate is reported only above a minimum number of observations, set at the top of
each module.

The unit tests (`tests/test_behavioral.py`) check each estimator against a regression on explicit dummy
variables and a covariance computed from its textbook formula. On a small synthetic record they check the
position replay, the decision panel, the event table and the round bets against slow implementations
written from the definitions, and the estimates of the three families against least squares on explicit
columns.

## Running it

Each stage starts one process per step under a memory ceiling, and can be interrupted and started again.
The extraction leaves a marker per chunk of the archive, or per window of blocks, and continues after the
last one; a marker also names what it covers, and the run stops if the archive or the tape has changed
since. A group of accounts that did not finish is built again from its first step, after the files of the
earlier attempt are removed. A group is marked as finished before the pieces of its trade table are
deleted, so once the pieces are gone the group can only be rebuilt after a new extraction. The tests refuse
to run while a group folder holds tables without being finished, because they read the tables of all groups
by pattern.

```bash
# 1. market tables and the trade table of a record, in pieces for 20 groups of accounts
.venv/bin/python scripts/68_behavioral_records.py --record v1
.venv/bin/python scripts/68_behavioral_records.py --record v2 --jobs 2

# 2. positions, signals, classes, decision panel, events and round bets, one group of accounts at a time
.venv/bin/python scripts/69_behavioral_classes.py --record v1 --jobs 2

# 3. the tests; tables go to <record>/results/<name>.txt and estimates to <name>.json
.venv/bin/python scripts/70_behavioral_tests.py --record v1
```

The record directories are `data/parquet/behavioral/v1` and `v2` unless `INTELLIFI_BEHAVIORAL_DIR` or
`--dir` says otherwise. The second record leaves out the markets of the first, so the first record's market
table has to exist before the second record's trades are extracted.

What the stages need, as observed on the first full runs on a 12-core workstation with 31 GB of memory
and one NVMe disk:

- The memory ceilings are 9 GB for the extraction of a record, at most 9 GB for a step of a group of
  accounts, and 14 or 18 GB for a test. Two groups of accounts side by side fit in 31 GB with room
  for the rest of the machine; reading from one disk, more than three gain little.
- The pieces of the trade table are the largest intermediate: 9.3 GB for the second record, and more for
  the first, which has 1.7 times as many fills. They are deleted group by group as the groups
  finish, so stage 2 frees disk as it goes.
- A group of accounts took 10 to 30 minutes. The tests of a record took from under one hour to a few hours,
  most of it in the tests on bets that won or lost.

## Reproducibility

Three properties of the tools decide whether two runs on the same data give the same tables.

**Incomplete joins under load.** DuckDB 1.5.2, running a query on several threads, sometimes returns none
or only a part of the rows of a join between Parquet files, without an error. The cause is its join filter
pushdown: a hash join passes a filter built from its keys to the scan on the other side, and the scan can
start using that filter before the join has received all of its input. It was seen only when the processors
were shared with other busy programs: with four times as many busy threads as processors, the query that
builds the bets of a group came back empty or incomplete in about one run in eight; with processors to
spare it was complete in 400 runs out of 400. With the pushdown switched off it was complete in 4,400
runs out of 4,400 under the same load. Every connection of the package is therefore opened by
`behavioral.connect`, which switches the pushdown off, and `events.build` stops when a group has no bet.
Any other DuckDB query with a join, run with that version on a busy machine, is exposed in the same way.

**Thresholds on computed amounts.** The engine adds floating-point numbers in the order its threads deliver
them, so the last digits of a sum change from run to run. A sum that should be exactly on a threshold then
falls on either side of it by chance: a position of exactly half a share, an order of exactly one dollar, a
price paid of exactly 0.15. A value that is exact in decimal can also be off in its last digit for a
second reason, the binary representation: 0.52 - 0.50 is stored as 0.0200000000000000018. Every comparison
of an amount or a price with a threshold is therefore made on the rounded value: six decimals for shares
and dollars, which is the precision of the amounts on the chain, and for values stored in single
precision; nine for prices, mean prices, paper gains, and the shares and interpolated quantiles of the
classification rule. This covers the flat rule and the one-share rule of the positions, the price bands of
the panel, of the events and of the round bets, the whole-dollar signal, the thresholds of the classes, the
bins of the price paid and of the size of a bet, and the window around break-even.

**Last digits of the estimates.** For the same reason the estimates themselves are reproducible to about
twelve significant digits, not to the last one. `scripts/70_behavioral_tests.py --compare <folder>` compares
the estimates of a run with those of an earlier one, value by value. Whole numbers must be equal; other
numbers may differ by one part in a billion of their size; a result that only one of the two folders holds
is listed as not compared.

Two steps that used to depend on the order of rows are fixed by an explicit rule: the last price of a
market-day in the first record is the median over the fills of the last second, and among equally quiet
six-hour windows the earliest is reported.

## Limits

- The classes are inferred from behaviour. The round-the-clock rule labels as automated some heavy traders
  who are people, and an account run by a person with the help of a program has no class of its own.
- An account is an address. One person can hold several, and one address can be shared.
- Positions start from zero at the beginning of each record: shares obtained outside the exchange, by
  splitting collateral or by transfer, are not seen, and a sale of such shares is read as a short position.
- The second record covers four months, so its events have a shorter history behind them than those of the
  first.
- The tests describe behaviour. A pattern consistent with a behavioural bias is not evidence that the
  account loses money because of it, and the returns are reported separately for that reason.
