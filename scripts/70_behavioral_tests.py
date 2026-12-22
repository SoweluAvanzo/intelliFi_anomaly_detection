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
from intellifi.behavioral import pipeline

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
