#!/usr/bin/env python
"""Behavioural tests, stage 1 of 3: the market tables and the trade table of a record of fills.

Two records are supported and are kept apart, each in its own directory under the behavioural data
directory (`config.BEHAVIORAL_DIR`, default data/parquet/behavioral):

  v1  the public archive of binary markets, data/external/polymarket_v1/daily_aligned
  v2  the fills on the two exchange contracts in use after 28 April 2026, data/parquet/tape_v2, limited to
      binary markets that are not part of a multi-outcome group and did not trade in the first record

Steps, run in this order unless --steps names a subset:

  markets  market table and daily prices                  mk.parquet, px.parquet
  fees     v1 only: markets that charged a taker fee      fee_mk.parquet
  trades   trade table of every account, in pieces for    f/k=<0..19>/
           20 groups of accounts; resumable
  shared   integer market ids, and the 5- and 15-minute   mkid.parquet, rounds.parquet
           rounds with the streak before each

For v2 the market tables are built from summaries written while the trades are extracted, so `trades` runs
before `markets`; --jobs splits the block windows of the tape over that many processes.

Every step runs in its own process under a memory ceiling (`intellifi.behavioral.pipeline`). The trade
table of the first record needs about 25 GB of free disk while it is being built.

    .venv/bin/python scripts/68_behavioral_records.py --record v1
    .venv/bin/python scripts/68_behavioral_records.py --record v2 --jobs 2
"""
from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from intellifi import config
from intellifi.archive import ARCHIVE_DIR
from intellifi.behavioral import pipeline, records
from intellifi.fills import TAPE_V2_DIR
from intellifi.tape_v2 import CONDITIONS

CLOB_TOKENS = config.PARQUET_DIR / "clob_markets" / "tokens.parquet"
ORDER = {"v1": ["markets", "fees", "trades", "shared"], "v2": ["trades", "markets", "shared"]}
CAPS = {"v1-markets": 6, "v1-fees": 6, "v1-trades": 9, "v2-trades": 8, "v2-markets": 6, "shared": 4}


def run(name, step, args, logs) -> None:
    t = time.time()
    print(f"=== {name} start {time.strftime('%H:%M:%S')}", flush=True)
    rc = pipeline.run_step(step, args, logs / f"{name}.log", CAPS[step])
    tail = (logs / f"{name}.log").read_text().strip().splitlines()[-1:]
    print(f"=== {name} {'done' if rc == 0 else 'FAILED'} after {round(time.time() - t)} s"
          + (f": {tail[0][:300]}" if tail else ""), flush=True)
    if rc != 0:
        raise SystemExit(f"{name} failed with exit status {rc}; see {logs / (name + '.log')}")


def v2_trades(a, rec, logs) -> None:
    nw = records.v2_windows(a.tape)[3]
    n = max(1, min(a.jobs, nw))
    cuts = [round(i * nw / n) for i in range(n + 1)]
    base = [a.tape, a.conditions, rec.dir, "--memory-limit", "5500MB", "--threads", 4]
    if a.exclude_mk:
        base += ["--exclude-mk", a.exclude_mk]
    with ThreadPoolExecutor(max_workers=n) as ex:
        futs = [ex.submit(run, f"trades_{lo:04d}", "v2-trades",
                          [*base, "--w0", lo, "--w1", hi - 1], logs)
                for lo, hi in pairwise(cuts) if hi > lo]
        for f in futs:
            f.result()
    done = len(list((rec.dir / "_done").glob("[0-9]*")))
    if done != nw:
        raise SystemExit(f"{done} of {nw} block windows extracted")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--record", required=True, choices=["v1", "v2"])
    ap.add_argument("--dir", type=Path, default=None,
                    help="record directory (default: <behavioural data directory>/<record>)")
    ap.add_argument("--steps", default=None, help="comma-separated subset of the steps")
    ap.add_argument("--archive", type=Path, default=ARCHIVE_DIR, help="v1: the archive directory")
    ap.add_argument("--tape", type=Path, default=TAPE_V2_DIR, help="v2: the directory of the tape")
    ap.add_argument("--conditions", type=Path, default=CONDITIONS, help="v2: registry of markets")
    ap.add_argument("--clob-tokens", type=Path, default=CLOB_TOKENS,
                    help="v2: names and tags of the markets")
    ap.add_argument("--exclude-mk", default=None,
                    help="v2: market table whose markets are left out (default: mk.parquet of the v1 "
                         "record in the behavioural data directory, whatever --dir is; 'none' to keep "
                         "every market)")
    ap.add_argument("--jobs", type=int, default=1, help="v2: processes for the trade extraction")
    a = ap.parse_args()

    rec = pipeline.Record(a.dir or config.BEHAVIORAL_DIR / a.record, a.record)
    logs = rec.dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    steps = a.steps.split(",") if a.steps else ORDER[a.record]
    unknown = set(steps) - set(ORDER[a.record])
    if unknown:
        raise SystemExit(f"steps not defined for {a.record}: {sorted(unknown)}")
    if a.record == "v2":
        if a.exclude_mk is None:
            a.exclude_mk = config.BEHAVIORAL_DIR / "v1" / "mk.parquet"
            if "trades" in steps and not Path(a.exclude_mk).exists():
                raise SystemExit(f"{a.exclude_mk} is missing: build the v1 record first, or pass "
                                 "--exclude-mk none")
        elif a.exclude_mk == "none":
            a.exclude_mk = None
    for s in [s for s in ORDER[a.record] if s in steps]:
        if s == "shared":
            run("shared", "shared", [rec.dir, rec.kind], logs)
        elif a.record == "v1":
            step, out = {"markets": ("v1-markets", rec.dir), "fees": ("v1-fees", rec.fee_mk),
                         "trades": ("v1-trades", rec.dir)}[s]
            run(s, step, [a.archive, out], logs)
        elif s == "trades":
            v2_trades(a, rec, logs)
        else:
            run("markets", "v2-markets", [rec.dir, a.conditions, a.clob_tokens, "--tape-dir", a.tape],
                logs)
    print("record directory:", rec.dir)


if __name__ == "__main__":
    main()
