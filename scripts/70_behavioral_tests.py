#!/usr/bin/env python
"""Behavioural tests, stage 3 of 3: the tests on the finished groups of accounts of a record.

Each test prints its tables to <results>/<name>.txt and writes its estimates to <results>/<name>.json
(default results directory: <record directory>/results).

  classes      sizes of the account classes and the checks of the classification
  h12_main     selling positions in gain and adding to positions in loss, last price of the day before
               between 0.10 and 0.90
  h12_twoway   the same with the account and the market-day-side both absorbed
  h12_sure     "automated" restricted to accounts that did something impossible by hand
  h12_wide     band 0.05-0.95
  h12_narrow   band 0.20-0.80
  h12_all      v1 only: without the exclusions for fee-charging markets and for the absent day
  h34          behaviour after a bet has won or lost
  h34_sure     the same, automated accounts split into certain cases and the rest
  h34_cluster  the same with errors clustered by week of settlement, and with time-since-bet bins
  h5           side of the bet against the last results in the 5- and 15-minute rounds
  h5_sure      "automated" restricted to accounts that did something impossible by hand
  cost_panel   what selling in gain and adding in loss cost: return after the close of positions in gain
               and in loss, sold or kept; price of the account's own sales and additions against the
               close and the payoff, with the fee; the cost by the account's own measure of the pattern
  cost_events  dollars staked, won and paid in fees on the bets opened after a bet has won or lost
  cost_rounds  return of bets against and with the last result as a share of the price paid, and by the
               account's own share of bets with the last result
  size_panel   selling in gain and adding in loss against the size of the account: by fifth of the
               accounts' median stake, per standard deviation of five measures of size, with the stake of
               the first bets on later days, and the accounts of each third of their own measure
  size_events  behaviour after a win by the stake of the bet and by the stake of the account's earlier bets
  size_rounds  side of the round bet after the last result by the dollars of the bet
  parties      who is on the other side of the trades: what each class of accounts gains from each other
               one, what the hand-operated accounts gain against each by their own measure and by the
               size of their bets, and who takes the other side of their sales and additions

The cost tests of the second record use the fee charged on each order, which the trade table does not
carry. It is read from the tape once (`--fees` forces it again) into fee_days.parquet and fee_bets.parquet
in the record directory. The first record's cost tests leave out the markets that charged a fee.

`parties` needs the two parties of every fill, which the stored tables do not keep together. They are read
from the raw record once (`--parties` forces it again; a few minutes, about 1 GB under <record>/cp),
reconciled fill for fill with the account tables, and the test runs only if they agree. When all the tests
are asked for and the raw record is not on this machine, `parties` is left out.

The check of the classification uses three inputs from outside the record when they exist, and skips the
corresponding part when they do not: on-chain contract code of a random sample of addresses
(data/parquet/entity/, written by scripts/37_account_types.py), the public profiles stored with the trade
and holder feeds (data/raw/data_api/), and a list of accounts publicly reported as bots or as people
(--named, a JSON list of {wallet, name, group, tier}).

One test at a time needs up to 18 GB of memory. --jobs runs several side by side while the sum of their
memory ceilings stays within --budget-gb.

    .venv/bin/python scripts/70_behavioral_tests.py --record v1
    .venv/bin/python scripts/70_behavioral_tests.py --record v2 --only h5,h5_sure
    .venv/bin/python scripts/70_behavioral_tests.py --record v2 --compare <folder of earlier results>
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from intellifi import config
from intellifi.archive import ARCHIVE_DIR
from intellifi.behavioral import pipeline
from intellifi.fills import TAPE_V2_DIR
from intellifi.tape_v2 import CONDITIONS

ENTITY = config.PARQUET_DIR / "entity"


def positive_int(s: str) -> int:
    n = int(s)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--record", required=True, choices=["v1", "v2"])
    ap.add_argument("--dir", type=Path, default=None,
                    help="record directory (default: <behavioural data directory>/<record>)")
    ap.add_argument("--results", type=Path, default=None,
                    help="where the results go (default: <record directory>/results)")
    ap.add_argument("--only", default=None, help="comma-separated names of the tests to run")
    ap.add_argument("--jobs", type=positive_int, default=1, help="tests run side by side")
    ap.add_argument("--budget-gb", type=float, default=24,
                    help="largest sum of memory ceilings of the tests running at once")
    ap.add_argument("--named", type=Path, default=None,
                    help="JSON list of publicly reported accounts (default: named_accounts.json in "
                         "the behavioural data directory, when present)")
    ap.add_argument("--profiles", type=Path, default=None,
                    help="JSON of public profiles (default: built from the stored feeds)")
    ap.add_argument("--codes", type=Path, default=ENTITY / "codes.parquet")
    ap.add_argument("--addr-sample", type=Path, default=ENTITY / "addr_sample.parquet")
    ap.add_argument("--fees", action="store_true",
                    help="v2: read the order fees from the tape again, also when the two tables exist")
    ap.add_argument("--parties", action="store_true",
                    help="read the two parties of every fill from the raw record again, also when the "
                         "tables exist")
    ap.add_argument("--archive", type=Path, default=ARCHIVE_DIR, help="v1: the archive directory")
    ap.add_argument("--exclude-mk", default=None,
                    help="v2: market table of the first record, as when the record was built (default: "
                         "<behavioural data directory>/v1/mk.parquet; 'none' to exclude nothing)")
    ap.add_argument("--compare", type=Path, default=None,
                    help="after the run, compare the estimates with those in this folder")
    ap.add_argument("--no-run", action="store_true", help="with --compare: only compare")
    a = ap.parse_args()

    rec = pipeline.Record(a.dir or config.BEHAVIORAL_DIR / a.record, a.record)
    results = a.results or rec.results
    only = a.only.split(",") if a.only else None
    failed = []
    if not a.no_run:
        results.mkdir(parents=True, exist_ok=True)
        for flag, path in (("--named", a.named), ("--profiles", a.profiles)):
            if path is not None and not path.exists():
                raise SystemExit(f"{flag}: {path} does not exist")
        named = a.named or config.BEHAVIORAL_DIR / "named_accounts.json"
        profiles = a.profiles or rec.dir / "profiles_local.json"
        feeds = config.RAW_DIR / "data_api"
        if (only is None or "classes" in only) and not profiles.exists() and feeds.exists():
            rc = pipeline.run_step("profiles", [config.RAW_DIR, profiles], results / "profiles.txt", 4)
            if rc != 0:
                profiles.unlink(missing_ok=True)
                print(f"the public profiles could not be built (see {results / 'profiles.txt'}): "
                      "the classes are reported without them", flush=True)
        # the optional inputs of the classes report are used when they are there
        inputs = {k: v for k, v in (("named", named), ("profiles", profiles), ("codes", a.codes),
                                    ("addr_sample", a.addr_sample)) if v.exists()}
        if pipeline.check_outputs(rec, remove_incomplete=True):
            raise SystemExit("damaged files in the record directory (listed above)")
        wants_cost = only is None or any(n in ("cost_panel", "cost_events") for n in only)
        have_fees = rec.fee_days.exists() and rec.fee_bets.exists()
        if a.record == "v2" and wants_cost and (a.fees or not have_fees):
            pipeline.ensure_event_controls(rec, results, a.jobs, a.budget_gb)
            rc = pipeline.run_step("fees", [TAPE_V2_DIR, CONDITIONS, rec.dir], results / "fees.txt")
            if rc != 0:
                for f in (rec.fee_days, rec.fee_bets):
                    f.unlink(missing_ok=True)
                raise SystemExit(f"the order fees could not be read from the tape (see {results / 'fees.txt'})")
        asked = only is not None and "parties" in only
        if (only is None or asked) and (a.parties or not rec.parties_checked.exists()):
            raw = a.archive if a.record == "v1" else TAPE_V2_DIR
            if not Path(raw).exists():
                if asked:
                    raise SystemExit(f"parties: the raw record {raw} is not on this machine")
                print(f"parties: left out, the raw record {raw} is not on this machine", flush=True)
            else:
                if a.record == "v1":
                    step, args = "parties-v1", [a.archive, rec.dir]
                else:
                    excl = a.exclude_mk or config.BEHAVIORAL_DIR / "v1" / "mk.parquet"
                    step, args = "parties-v2", [TAPE_V2_DIR, CONDITIONS, rec.dir]
                    if str(excl) != "none":
                        if not Path(excl).exists():
                            raise SystemExit(f"{excl} is missing: pass the market table of the first record "
                                             "with --exclude-mk, or 'none'")
                        args += ["--exclude-mk", excl]
                rc = pipeline.run_step(step, args, results / "parties_extract.txt")
                if rc == 0:
                    rc = pipeline.run_step("parties-check", [rec.dir], results / "parties_check.txt")
                if rc != 0:
                    raise SystemExit("the two parties of the fills could not be read or do not reconcile with "
                                     f"the account tables (see {results / 'parties_extract.txt'} and "
                                     f"{results / 'parties_check.txt'})")
        status = pipeline.run_tests(rec, only=only, jobs=a.jobs, budget_gb=a.budget_gb,
                                    results=results, **inputs)
        failed = sorted(k for k, v in status.items() if v != 0)
    if a.compare:
        rep = pipeline.compare_results(a.compare, results, names=only)
        failed += [f"compare:{k}" for k, r in rep.items()
                   if r.get("different") or r.get("structure") or (only and r.get("missing"))]
    if failed:
        raise SystemExit(f"failed: {failed}")
    print("results:", results)


if __name__ == "__main__":
    main()
