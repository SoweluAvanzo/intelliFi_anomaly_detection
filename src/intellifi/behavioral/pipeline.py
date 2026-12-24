"""Order of the steps on a record, each one in its own memory-capped process.

A record directory holds everything derived from one record of fills:

  mk.parquet, px.parquet     market table and daily prices (`records`)
  fee_mk.parquet             first record only: markets that charged a fee
  mkid.parquet               integer market ids
  rounds.parquet             5- and 15-minute rounds with the streak before each
  f/k=<K>/                   pieces of the trade table of account group K, removed once the group is built
  c<KK>/                     outputs of account group K: sig, [sig_even, sig_odd], anchors, acct, panel, ev,
                             ev2, bets, log.txt and an empty file DONE
  sure_wid.parquet           accounts that did something impossible by hand
  results/                   printed tables (.txt) and estimates (.json) of every test

Every step runs as `python -m intellifi.behavioral <step>` inside `systemd-run --user --scope` with a memory
ceiling and no swap, so a step that outgrows its ceiling is killed alone instead of taking the machine
down. Where `systemd-run` is not available the steps run without the ceiling; DuckDB's own memory limits
still apply.
"""
from __future__ import annotations

import fcntl
import glob
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

import pyarrow.parquet as pq

from . import HALF_SAMPLE_CLASSES, N_CLASSES, records

# memory ceilings in GB, from the peaks measured on the two records
CAPS = {"consolidate": 6, "positions": 7, "signals": 6, "anchors": 6, "accounts": 3, "panel": 7,
        "events": 9, "bets": 6, "events-past": 5, "classes": 8, "certain": 3, "test-panel": 14,
        "test-twoway": 14, "test-events": 14, "test-cluster": 14, "test-rounds": 18, "fees": 8,
        "test-cost-panel": 14, "test-cost-events": 14, "test-cost-rounds": 12, "parties-v1": 11,
        "parties-v2": 11, "parties-check": 6, "test-parties": 16, "test-size-panel": 16,
        "test-size-events": 14, "test-size-rounds": 12}
# the steps that read the event tables with their past-only controls
EVENT_STEPS = ("test-events", "test-cluster", "test-cost-panel", "test-cost-events", "test-parties",
               "test-size-panel", "test-size-events")
CLASS_FILES = ("acct", "sig", "anchors", "panel", "ev", "bets")
INTERMEDIATES = ("f.parquet", "rows.parquet", "eod.parquet", "entries.parquet")


@dataclass(frozen=True)
class Record:
    """Paths inside a record directory. `kind` is 'v1' (the archive) or 'v2' (the exchanges in use after
    the migration); only the first has the fee and absent-day exclusions."""
    dir: Path
    kind: str

    def __post_init__(self):
        if self.kind not in ("v1", "v2"):
            raise ValueError(f"record kind must be 'v1' or 'v2', not {self.kind!r}")
        object.__setattr__(self, "dir", Path(self.dir))

    @property
    def mk(self) -> Path:
        return self.dir / "mk.parquet"

    @property
    def px(self) -> Path:
        return self.dir / "px.parquet"

    @property
    def fee_mk(self) -> Path:
        return self.dir / "fee_mk.parquet"

    @property
    def mkid(self) -> Path:
        return self.dir / "mkid.parquet"

    @property
    def rounds(self) -> Path:
        return self.dir / "rounds.parquet"

    @property
    def certain(self) -> Path:
        return self.dir / "sure_wid.parquet"

    @property
    def fee_days(self) -> Path:
        return self.dir / "fee_days.parquet"

    @property
    def fee_bets(self) -> Path:
        return self.dir / "fee_bets.parquet"

    @property
    def parties(self) -> Path:
        """Folder of the tables that keep the two parties of every fill (`counterparty`)."""
        return self.dir / "cp"

    @property
    def parties_checked(self) -> Path:
        """Written when the tables of the two parties reconcile with the account tables."""
        return self.parties / "checked.json"

    @property
    def results(self) -> Path:
        return self.dir / "results"

    def chunks(self, k: int) -> Path:
        return self.dir / "f" / f"k={k}"

    def class_dir(self, k: int) -> Path:
        return self.dir / f"c{k:02d}"

    def done(self) -> list[int]:
        return [k for k in range(N_CLASSES) if (self.class_dir(k) / "DONE").exists()]


# ------------------------------------------------------------------------------------------------- processes
_scope_ok: bool | None = None


def _scope_available() -> bool:
    """Whether a transient user scope can be started here (checked once)."""
    global _scope_ok
    if _scope_ok is None:
        exe = shutil.which("systemd-run")
        _scope_ok = bool(exe) and subprocess.run(
            [exe, "--user", "--scope", "-q", "true"], capture_output=True, check=False).returncode == 0
        if not _scope_ok:
            print("systemd-run is not usable here: steps run without a memory ceiling", flush=True)
    return _scope_ok


def step_command(step: str, args, mem_gb: float | None = None) -> list[str]:
    """Command line of one step, with its memory ceiling when the machine supports one."""
    cmd = [sys.executable, "-m", "intellifi.behavioral", step, *[str(a) for a in args]]
    mem = CAPS.get(step) if mem_gb is None else mem_gb
    if mem and _scope_available():
        cmd = ["systemd-run", "--user", "--scope", "-q", "-p", f"MemoryMax={mem}G",
               "-p", "MemorySwapMax=0", *cmd]
    return cmd


def run_step(step: str, args, out, mem_gb: float | None = None, append: bool = False) -> int:
    """Run one step with its printed output written to the file `out`. Returns the exit status.

    The step imports the same copy of the package as the caller, whatever else is installed."""
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = os.pathsep.join([src, *filter(None, [env.get("PYTHONPATH")])])
    with open(out, "a" if append else "w") as fh:
        return subprocess.run(step_command(step, args, mem_gb), stdout=fh, stderr=subprocess.STDOUT,
                              check=False, env=env).returncode


def _free_mem_gb() -> float:
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable"):
                    return int(line.split()[1]) / 1048576
    except OSError:
        pass
    return float("inf")


# --------------------------------------------------------------------------------------------- shared tables
def shared_tables(rec: Record) -> dict:
    """Integer market ids and the round table of a record, from its market table."""
    from . import rounds
    n = rounds.market_ids(rec.mk, rec.mkid)
    r = rounds.rounds_table(rec.mk, rec.rounds)
    t_end = records.data_end(rec.mk)
    print("markets", n, "rounds", r, "data end", t_end)
    return {"markets": n, "rounds": r, "data_end": t_end}


# ------------------------------------------------------------------------------------------ one account group
def build_class(rec: Record, k: int, half_samples: bool | None = None,
                keep_intermediates: bool = False) -> bool:
    """All outputs of account group `k`: trade table, positions, signals, classes, decision panel, events
    and round bets. Returns False, with the reason at the end of the group's log, when a step fails.

    A group that did not finish is rebuilt from its first step, after the outputs and scratch files of the
    earlier attempt are removed. Once it has finished, DONE is written and then, unless `keep_intermediates`,
    the heavy intermediate files and the pieces of its trade table are removed; a removal that was
    interrupted is completed by the next call."""
    d = rec.class_dir(k)
    if (d / "DONE").exists():
        if not keep_intermediates:
            _remove_inputs(rec, k)
        print(f"class {k} already done", flush=True)
        return True
    shutil.rmtree(_removing(rec, k), ignore_errors=True)
    for need in (rec.mk, rec.px, rec.mkid, rec.rounds):
        if not need.exists():
            raise FileNotFoundError(f"{need} is missing: build the tables of the record first")
    if not glob.glob(f"{rec.chunks(k)}/*.parquet"):
        raise FileNotFoundError(f"no pieces of the trade table under {rec.chunks(k)}")
    d.mkdir(parents=True, exist_ok=True)
    _clear_scratch(d)
    for name in (*CLASS_FILES, "ev2", "sig_even", "sig_odd"):
        (d / f"{name}.parquet").unlink(missing_ok=True)
    log = d / "log.txt"
    log.write_text("")
    half = (k < HALF_SAMPLE_CLASSES) if half_samples is None else half_samples
    t_end = records.data_end(rec.mk)
    f = d / "f.parquet"
    steps = [("consolidate", [rec.chunks(k), f]),
             ("positions", [f, d]),
             ("signals", [f, d / "sig.parquet"])]
    if half:                      # even and odd weeks, for the stability check of the classes
        steps += [("signals", [f, d / "sig_even.parquet", "--weeks", "even"]),
                  ("signals", [f, d / "sig_odd.parquet", "--weeks", "odd"])]
    steps += [("anchors", [f, d / "anchors.parquet"]),
              ("accounts", [d / "sig.parquet", d / "acct.parquet", k]),
              ("panel", [d, rec.dir, d / "acct.parquet"]),
              ("events", [d, rec.dir, d / "acct.parquet", d / "ev.parquet", rec.mkid,
                          "--t-end", t_end]),
              ("bets", [d, rec.rounds, d / "acct.parquet", d / "bets.parquet"])]
    for step, args in steps:
        with open(log, "a") as fh:
            fh.write(f"=== {step} {time.strftime('%H:%M:%S')}\n")
        if step == "events":      # the heaviest step: one at a time across the groups built side by side
            with open(rec.dir / ".evlock", "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                rc = run_step(step, args, log, append=True)
        else:
            rc = run_step(step, args, log, append=True)
        if rc != 0:
            with open(log, "a") as fh:
                fh.write(f"class {k}: step {step} failed with exit status {rc}\n")
            print(f"class {k}: step {step} failed with exit status {rc} (see {log})", flush=True)
            return False
    os.sync()                     # the outputs are on disk before anything they were built from is removed
    (d / "DONE").touch()
    with open(log, "a") as fh:
        fh.write(f"=== done {time.strftime('%H:%M:%S')}\n")
    if not keep_intermediates:
        _remove_inputs(rec, k)
    return True


def _clear_scratch(d: Path) -> None:
    """Remove the scratch databases and spill folders that a step leaves in a group folder when it is killed."""
    for p in [*d.glob("*.db"), *d.glob("*.wal")]:
        p.unlink(missing_ok=True)
    for p in [*d.glob("_spill*"), *d.glob("*.spill")]:
        shutil.rmtree(p, ignore_errors=True)


def _removing(rec: Record, k: int) -> Path:
    return rec.dir / "f" / f".removing_k={k}"


def _remove_inputs(rec: Record, k: int) -> None:
    """Remove the heavy intermediates of a finished group and the pieces of its trade table.

    The folder of the pieces is renamed in one step before it is deleted, so a deletion that is interrupted
    never leaves a folder with a part of the pieces under the name the next build would read."""
    d = rec.class_dir(k)
    for name in INTERMEDIATES:
        (d / name).unlink(missing_ok=True)
    _clear_scratch(d)
    gone = _removing(rec, k)
    shutil.rmtree(gone, ignore_errors=True)
    if rec.chunks(k).exists():
        os.replace(rec.chunks(k), gone)
        shutil.rmtree(gone, ignore_errors=True)


def build_classes(rec: Record, ks=None, jobs: int = 2, min_free_mem_gb: float = 10,
                  min_free_disk_gb: float = 12, stagger_s: float = 60, **kw) -> dict[int, bool]:
    """Build the account groups `ks` (default: all), at most `jobs` side by side.

    Two groups run whenever `jobs` allows; a further one starts only while `min_free_mem_gb` of memory and
    `min_free_disk_gb` of disk are free. Starts are `stagger_s` seconds apart so that the heavy first steps
    of two groups do not coincide."""
    if jobs < 1:
        raise ValueError("jobs must be at least 1")
    ks = list(range(N_CLASSES)) if ks is None else list(ks)
    missing = [str(p) for p in (rec.mk, rec.px, rec.mkid, rec.rounds) if not p.exists()]
    if missing:
        raise FileNotFoundError(f"build the tables of the record first; missing: {', '.join(missing)}")
    ok: dict[int, bool] = {}
    running: dict = {}
    lock = threading.Lock()

    def job(k):
        try:
            res = build_class(rec, k, **kw)
        except Exception as e:  # noqa: BLE001 - reported per group, the others continue
            print(f"class {k}: {e!r}", flush=True)
            res = False
        with lock:
            ok[k] = res
            running.pop(k, None)

    for k in ks:
        while True:
            with lock:
                n = len(running)
            free_disk = shutil.disk_usage(rec.dir).free / 2 ** 30
            if n < min(jobs, 2) or (n < jobs and _free_mem_gb() >= min_free_mem_gb
                                    and free_disk >= min_free_disk_gb):
                break
            time.sleep(10)
        print(f"class {k} start {time.strftime('%H:%M:%S')} running={n} "
              f"mem_free={_free_mem_gb():.0f}G disk_free={free_disk:.0f}G", flush=True)
        th = threading.Thread(target=job, args=(k,))
        with lock:
            running[k] = th
        th.start()
        already = (rec.class_dir(k) / "DONE").exists()
        if k != ks[-1] and not already:
            time.sleep(stagger_s)
    while True:
        with lock:
            ths = list(running.values())
        if not ths:
            break
        for th in ths:
            th.join()
    print(f"ALL CLASSES FINISHED {time.strftime('%H:%M:%S')}: "
          f"{sum(ok.values())} of {len(ks)} built", flush=True)
    return ok


# ------------------------------------------------------------------------------------------------------ tests
@dataclass(frozen=True)
class Job:
    name: str
    step: str
    args: tuple
    mem_gb: float


def test_jobs(rec: Record, results: Path | None = None, named=None, profiles=None, codes=None,
              addr_sample=None) -> list[Job]:
    """The tests of a record, in the order they are reported. Each writes <name>.txt and <name>.json."""
    out = Path(results) if results else rec.results
    P, A = f"{rec.dir}/c*/panel.parquet", f"{rec.dir}/c*/acct.parquet"
    E, B = f"{rec.dir}/c*/ev2.parquet", f"{rec.dir}/c*/bets.parquet"
    excl = ("--gap-mk", rec.mk, "--fee-mk", rec.fee_mk) if rec.kind == "v1" else ()
    sure = ("--certain", rec.certain)

    def j(name, step, *args):
        return Job(name, step, tuple(args), CAPS[step])

    def panel(name, lo, hi, *extra):
        return j(name, "test-panel", P, A, rec.mkid, out / f"{name}.json", "--lo", lo, "--hi", hi,
                 *extra)

    cls_args = [rec.dir, out / "classes.json"]
    for flag, val in (("--named", named), ("--profiles", profiles), ("--codes", codes),
                      ("--addr-sample", addr_sample)):
        if val:
            cls_args += [flag, val]
    jobs = [j("classes", "classes", *cls_args),
            panel("h12_main", 0.10, 0.90, *excl),
            j("h12_twoway", "test-twoway", P, A, rec.mkid, out / "h12_twoway.json", "--lo", 0.10,
              "--hi", 0.90, *excl),
            panel("h12_sure", 0.10, 0.90, *excl, *sure),
            panel("h12_wide", 0.05, 0.95, *excl),
            panel("h12_narrow", 0.20, 0.80, *excl)]
    if rec.kind == "v1":          # the same test without the two exclusions, to show what they change
        jobs.append(panel("h12_all", 0.10, 0.90))
    jobs += [j("h34", "test-events", E, out / "h34.json"),
             j("h34_sure", "test-events", E, out / "h34_sure.json", *sure),
             j("h34_cluster", "test-cluster", E, out / "h34_cluster.json"),
             j("h5", "test-rounds", B, rec.rounds, out / "h5.json"),
             j("h5_sure", "test-rounds", B, rec.rounds, out / "h5_sure.json", *sure)]
    # what the patterns cost; the fee tables exist for the second record once `fees` has run
    days = ("--fees", rec.fee_days) if rec.kind == "v2" and rec.fee_days.exists() else ()
    bets = ("--fees", rec.fee_bets) if rec.kind == "v2" and rec.fee_bets.exists() else ()
    fee_mk = ("--fee-mk", rec.fee_mk, "--mkid", rec.mkid) if rec.kind == "v1" else ()
    jobs += [j("cost_panel", "test-cost-panel", P, A, rec.mkid, rec.px, out / "cost_panel.json",
               "--lo", 0.10, "--hi", 0.90, "--ev-glob", E, *excl, *days),
             j("cost_events", "test-cost-events", E, out / "cost_events.json", *bets, *fee_mk),
             j("cost_rounds", "test-cost-rounds", B, out / "cost_rounds.json")]
    # the patterns against the size of the account; the dollars traded need the tables of `counterparty`
    volume = rec.parties / "volume.parquet"
    jobs += [j("size_panel", "test-size-panel", P, A, rec.mkid, rec.px, E, out / "size_panel.json",
               "--lo", 0.10, "--hi", 0.90, *excl, *(("--volume", volume) if volume.exists() else ())),
             j("size_events", "test-size-events", E, out / "size_events.json"),
             j("size_rounds", "test-size-rounds", B, out / "size_rounds.json")]
    # who is on the other side of the trades: only once the two parties of every fill have been extracted
    # and reconciled with the account tables (`counterparty.check`)
    if rec.parties_checked.exists():
        jobs.append(j("parties", "test-parties", rec.dir, P, A, rec.mkid, rec.px, E, out / "parties.json",
                      "--lo", 0.10, "--hi", 0.90, *excl))
    return jobs


def _pool(jobs: list[Job], out: Path, n: int, budget_gb: float) -> dict[str, int]:
    """Run jobs at most `n` at a time while the sum of their memory ceilings stays within `budget_gb`."""
    if n < 1:
        raise ValueError("jobs must be at least 1")
    pending, running, status = list(jobs), {}, {}

    def run(job):
        t = time.time()
        (out / f"{job.name}.json").unlink(missing_ok=True)   # no estimates of an earlier run if this one fails
        rc = run_step(job.step, job.args, out / f"{job.name}.txt", job.mem_gb)
        print(f"=== {job.name} {'done' if rc == 0 else f'FAILED (exit status {rc})'} "
              f"{time.strftime('%H:%M:%S')} after {round(time.time() - t)} s", flush=True)
        return rc

    with ThreadPoolExecutor(max_workers=max(n, 1)) as ex:
        while pending or running:
            for job in list(pending):
                used = sum(r.mem_gb for r in running.values())
                if len(running) < n and (not running or used + job.mem_gb <= budget_gb):
                    running[ex.submit(run, job)] = job
                    pending.remove(job)
                else:
                    break                      # keep the reporting order
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for fut in done:
                status[running.pop(fut).name] = fut.result()
    return status


def ensure_event_controls(rec: Record, out: Path, jobs: int = 1, budget_gb: float = 24) -> dict[str, int]:
    """Build the event tables with their past-only controls (`events.add_past`) for the finished groups whose
    table is missing or older than its events. Returns exit status by job name."""
    past = [Job(f"past_c{k:02d}", "events-past",
                (rec.class_dir(k) / "ev.parquet", rec.mk, rec.mkid, rec.class_dir(k) / "ev2.parquet"),
                CAPS["events-past"])
            for k in rec.done() if _stale(rec.class_dir(k) / "ev2.parquet", rec.class_dir(k) / "ev.parquet")]
    status = _pool(past, Path(out), max(jobs, 1), budget_gb)
    if any(status.values()):
        raise RuntimeError("the past-only controls could not be built for every group")
    for job in past:
        (Path(out) / f"{job.name}.txt").unlink(missing_ok=True)
    return status


def run_tests(rec: Record, only=None, jobs: int = 1, budget_gb: float = 24, results=None,
              **inputs) -> dict[str, int]:
    """Run the tests of a record on the account groups that are finished. Returns exit status by name.

    The events tables get their past-only controls first (`events.add_past`), and the list of accounts
    that did something impossible by hand is rebuilt before the tests that use it."""
    out = Path(results) if results else rec.results
    out.mkdir(parents=True, exist_ok=True)
    done = rec.done()
    if not done:
        raise RuntimeError(f"no finished account group under {rec.dir}")
    partial = unfinished_with_outputs(rec)
    if partial:
        raise RuntimeError(
            f"groups {partial} under {rec.dir} are not finished but hold tables that the tests would read; "
            "finish them (scripts/69_behavioral_classes.py) or move their folders away")
    todo = test_jobs(rec, out, **inputs)
    if only:
        unknown = set(only) - {j.name for j in todo}
        if unknown:
            raise ValueError(f"unknown tests: {sorted(unknown)}")
        todo = [j for j in todo if j.name in only]
    status: dict[str, int] = {}
    if any(j.step in EVENT_STEPS for j in todo):
        status.update(ensure_event_controls(rec, out, jobs, budget_gb))
    if any("--certain" in j.args for j in todo):
        rc = run_step("certain", [rec.dir], out / "certain.txt")
        status["certain"] = rc
        if rc != 0:
            raise RuntimeError(f"the list of certain cases failed (see {out / 'certain.txt'})")
    status.update(_pool(todo, out, jobs, budget_gb))
    failed = [k for k, v in status.items() if v != 0]
    print("ALL TESTS FINISHED" + (f"; FAILED: {failed}" if failed else ""), flush=True)
    return status


def _stale(target: Path, source: Path) -> bool:
    """Whether `target` is absent or older than the file it is made from."""
    return not target.exists() or target.stat().st_mtime < source.stat().st_mtime


def unfinished_with_outputs(rec: Record) -> list[int]:
    """Groups without DONE whose folder holds tables that the tests read by pattern."""
    done = set(rec.done())
    return [k for k in range(N_CLASSES) if k not in done
            and any((rec.class_dir(k) / f"{name}.parquet").exists() for name in (*CLASS_FILES, "ev2"))]


# -------------------------------------------------------------------------------------------------- integrity
# tables that have rows whenever the group has accounts; the others can be empty in a small record
MUST_HAVE_ROWS = ("acct", "sig", "ev")


def check_outputs(rec: Record, remove_incomplete: bool = False) -> int:
    """Number of damaged files among the tables of a record and the outputs of its finished groups.

    A file counts as damaged when it cannot be opened, or when it has no rows and is one of the market table,
    the daily prices, the market ids, or a group's account, signal and event tables. The round table, the
    decision panel, the anchors and the round bets can be empty in a small record; an empty one is reported
    and not counted. With `remove_incomplete`, events tables with past-only controls (ev2) that cannot be
    opened are deleted so that they are rebuilt."""
    bad = n = 0

    def check(p: Path, need_rows: bool) -> int:
        try:
            rows = pq.read_metadata(p).num_rows
        except Exception as e:  # noqa: BLE001 - any failure to open the file is the finding
            print("DAMAGED", p, repr(e)[:80])
            return 1
        if rows <= 0:
            print("DAMAGED" if need_rows else "empty", p, "no rows")
            return int(need_rows)
        return 0

    for k in rec.done():
        n += 1
        for name in CLASS_FILES:
            bad += check(rec.class_dir(k) / f"{name}.parquet", name in MUST_HAVE_ROWS)
    for p in sorted(rec.dir.glob("c??/ev2.parquet")):
        try:
            pq.read_metadata(p)
        except Exception as e:  # noqa: BLE001
            if remove_incomplete:
                p.unlink()
                print("removed incomplete", p)
            else:
                print("DAMAGED", p, repr(e)[:80])
                bad += 1
    for p in (rec.mk, rec.px, rec.mkid):
        bad += check(p, True)
    bad += check(rec.rounds, False)
    print(f"finished classes checked: {n}; damaged files: {bad}")
    if bad:
        print("To rebuild a group: delete DONE in its folder and build it again. Once the pieces of its trade "
              f"table are gone ({rec.dir}/f), the record has to be extracted again first, after deleting "
              f"{rec.dir}/_done.")
    return bad


# ------------------------------------------------------------------------------------------------ comparison
ABS_TOL = 1e-15          # two numbers this close are the same whatever their size (zeros up to rounding)


def _same_number(a, b, tol: float) -> bool:
    if isinstance(a, int) and isinstance(b, int):
        return a == b
    fa, fb = float(a), float(b)
    if math.isnan(fa) or math.isnan(fb):
        return math.isnan(fa) and math.isnan(fb)
    if math.isinf(fa) or math.isinf(fb):
        return fa == fb
    return abs(fa - fb) <= max(tol * max(abs(fa), abs(fb)), ABS_TOL)


def _walk(a, b, path, tol, out):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b), key=str):
            if k not in a or k not in b:
                out["structure"].append(f"{path}/{k}: only in the {'second' if k not in a else 'first'}")
            else:
                _walk(a[k], b[k], f"{path}/{k}", tol, out)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out["structure"].append(f"{path}: lengths {len(a)} and {len(b)}")
        for i, (x, y) in enumerate(zip(a, b, strict=False)):
            _walk(x, y, f"{path}[{i}]", tol, out)
    elif isinstance(a, bool) or isinstance(b, bool):
        out["values"] += 1
        if type(a) is not type(b) or a != b:
            out["different"].append(f"{path}: {a!r} and {b!r}")
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)):
        out["values"] += 1
        fa, fb = float(a), float(b)
        if math.isfinite(fa) and math.isfinite(fb):
            out["max_abs_diff"] = max(out["max_abs_diff"], abs(fa - fb))
        if not _same_number(a, b, tol):
            out["different"].append(f"{path}: {a!r} and {b!r}")
    else:
        out["values"] += 1
        if a != b:
            out["different"].append(f"{path}: {a!r} and {b!r}")


def compare_json(a, b, tol: float = 1e-9) -> dict:
    """Compare two result objects value by value.

    Whole numbers must be equal. Other numbers match when they differ by at most `tol` relative to the
    larger of the two, or by less than 1e-15 whatever their size. The estimates are sums over rows that
    DuckDB returns in an order that can change between runs, so the last digits of a floating-point result
    are not reproducible and exact equality is not required. A true or false value matches only itself."""
    out = {"values": 0, "max_abs_diff": 0.0, "different": [], "structure": []}
    _walk(a, b, "", tol, out)
    return out


def compare_results(dir_a, dir_b, names=None, tol: float = 1e-9) -> dict[str, dict]:
    """Compare the result files (<name>.json) of two folders; `names` defaults to those in either.

    A result that only one folder has is reported as not compared, with the key "missing" in its entry."""
    da, db = Path(dir_a), Path(dir_b)
    if names is None:
        names = sorted({p.stem for p in da.glob("*.json")} | {p.stem for p in db.glob("*.json")})
    rep = {}
    for n in names:
        fa, fb = da / f"{n}.json", db / f"{n}.json"
        if not fa.exists() or not fb.exists():
            where = [str(d) for d, f in ((da, fa), (db, fb)) if not f.exists()]
            rep[n] = {"missing": where}
            print(f"{n:14s} NOT COMPARED: no {n}.json in {' nor in '.join(where)}")
            continue
        with open(fa) as ha, open(fb) as hb:
            rep[n] = compare_json(json.load(ha), json.load(hb), tol)
        r = rep[n]
        verdict = "same" if not r["different"] and not r["structure"] else "DIFFERENT"
        print(f"{n:14s} {verdict}: values {r['values']:,}, largest gap {r['max_abs_diff']:.3g}, "
              f"beyond tolerance {len(r['different'])}, structure {len(r['structure'])}")
        for line in (r["structure"] + r["different"])[:8]:
            print("     ", line)
    return rep
