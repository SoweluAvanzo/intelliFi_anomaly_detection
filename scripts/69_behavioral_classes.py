#!/usr/bin/env python
"""Behavioural tests, stage 2 of 3: everything derived per account, one group of accounts at a time.

The accounts of a record are split into 20 groups by a hash of the address, so that no step has to hold
the whole record. For each group (`intellifi.behavioral.pipeline.build_class`):

  consolidate  the trade table of the group from its pieces
  positions    position histories: every trade labelled open, add or reduce
  signals      behaviour signals per account; for the first four groups also on even and on odd weeks
  anchors      behaviour that cannot be produced by hand
  accounts     the class of every account: human, automated, occasional, unclassified
  panel        the daily decision panel for the selling and adding tests
  events       settled bets with the behaviour before and after them
  bets         first bets in the 5- and 15-minute rounds

A group that finished leaves an empty file DONE in its directory c<KK> and is skipped on the next run; a
group that failed is rebuilt from its first step, and its log.txt ends with the step that failed. The
pieces of the trade table and the heavy intermediates of a group are deleted when it finishes, which is
what keeps the disk use bounded: pass --keep-intermediates only on a small record.

Every step runs in its own process under a memory ceiling. Two groups side by side need about 16 GB of
memory; reading from one disk, more than three gain little.

    .venv/bin/python scripts/69_behavioral_classes.py --record v1 --jobs 2
    .venv/bin/python scripts/69_behavioral_classes.py --record v2 --classes 0-3
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from intellifi import config
from intellifi.behavioral import N_CLASSES, pipeline


def parse_classes(s: str) -> list[int]:
    ks: list[int] = []
    for part in s.split(","):
        lo, _, hi = part.partition("-")
        ks += list(range(int(lo), int(hi or lo) + 1))
    bad = [k for k in ks if not 0 <= k < N_CLASSES]
    if bad:
        raise argparse.ArgumentTypeError(f"groups are numbered 0 to {N_CLASSES - 1}: {bad}")
    return sorted(set(ks))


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
    ap.add_argument("--classes", type=parse_classes, default=list(range(N_CLASSES)),
                    help="groups to build, such as 0-19 or 0,3,7 (default: all)")
    ap.add_argument("--jobs", type=positive_int, default=2, help="groups built side by side")
    ap.add_argument("--min-free-mem-gb", type=float, default=10,
                    help="memory that must be free before a third or later group starts")
    ap.add_argument("--min-free-disk-gb", type=float, default=12)
    ap.add_argument("--stagger", type=float, default=60, help="seconds between two starts")
    ap.add_argument("--keep-intermediates", action="store_true")
    a = ap.parse_args()

    rec = pipeline.Record(a.dir or config.BEHAVIORAL_DIR / a.record, a.record)
    ok = pipeline.build_classes(rec, a.classes, jobs=a.jobs, min_free_mem_gb=a.min_free_mem_gb,
                                min_free_disk_gb=a.min_free_disk_gb, stagger_s=a.stagger,
                                keep_intermediates=a.keep_intermediates)
    failed = sorted(k for k, v in ok.items() if not v)
    damaged = pipeline.check_outputs(rec)
    if failed or damaged:
        raise SystemExit(f"groups that failed: {failed}; damaged files: {damaged}")


if __name__ == "__main__":
    main()
