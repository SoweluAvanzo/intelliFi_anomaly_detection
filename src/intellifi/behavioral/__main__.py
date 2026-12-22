"""One step of the behavioural pipeline, as a process of its own.

    python -m intellifi.behavioral <step> <arguments>

`pipeline` starts every step through this entry point so that each one has its own memory ceiling. The
steps and their arguments mirror the library functions; `python -m intellifi.behavioral <step> -h` lists
them.
"""
from __future__ import annotations

import argparse


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m intellifi.behavioral", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="step", required=True)

    def add(name, *positional, **options):
        p = sub.add_parser(name)
        for a in positional:
            p.add_argument(a)
        for flag, kw in options.items():
            p.add_argument("--" + flag.replace("_", "-"), **kw)
        return p

    mem = {"default": None, "help": "DuckDB memory limit, such as 4GB"}
    thr = {"type": int, "default": None}
    # the two records
    add("v1-markets", "archive_dir", "out_dir", memory_limit=mem, threads=thr)
    add("v1-fees", "archive_dir", "out", memory_limit=mem, threads=thr)
    add("v1-trades", "archive_dir", "out_dir", memory_limit=mem, threads=thr)
    add("v2-trades", "tape_dir", "conditions", "out_dir", exclude_mk={"default": None},
        w0={"type": int, "default": None}, w1={"type": int, "default": None}, memory_limit=mem,
        threads=thr)
    add("v2-markets", "out_dir", "conditions", "clob_tokens", tape_dir={"default": None})
    add("shared", "record_dir", "kind")
    # one group of accounts
    add("consolidate", "chunk_dir", "out", memory_limit=mem, threads=thr)
    add("positions", "trades", "out_dir", memory_limit=mem, threads=thr)
    add("signals", "trades", "out", weeks={"choices": ["all", "even", "odd"], "default": "all"},
        memory_limit=mem, threads=thr)
    add("anchors", "trades", "out", memory_limit=mem, threads=thr)
    add("accounts", "signals", "out", "k")
    add("panel", "class_dir", "market_dir", "acct", out={"default": None}, memory_limit=mem,
        threads=thr)
    add("events", "class_dir", "market_dir", "acct", "out", "mkid",
        t_end={"type": int, "default": None}, memory_limit=mem, threads=thr)
    add("events-past", "ev", "mk", "mkid", "out")
    add("bets", "class_dir", "rounds", "acct", "out")
    # the whole record
    add("certain", "record_dir", out={"default": None})
    add("classes", "record_dir", "out_json", named={"default": None}, profiles={"default": None},
        codes={"default": None}, addr_sample={"default": None})
    add("profiles", "raw_dir", "out_json")
    band = {"lo": {"type": float, "default": 0.10}, "hi": {"type": float, "default": 0.90},
            "gap_mk": {"default": None}, "fee_mk": {"default": None}}
    add("test-panel", "panel_glob", "acct_glob", "mkid", "out_json", certain={"default": None},
        **band)
    add("test-twoway", "panel_glob", "acct_glob", "mkid", "out_json", **band)
    add("test-events", "ev_glob", "out_json", certain={"default": None},
        only={"default": None, "help": "names of the groups of accounts, separated by semicolons"},
        all_markets={"action": "store_true"})
    add("test-cluster", "ev_glob", "out_json",
        only={"default": None, "help": "names of the groups of accounts, separated by semicolons"})
    add("test-rounds", "bets_glob", "rounds", "out_json", certain={"default": None})
    return ap


def _tuned(a) -> dict:
    """The memory and thread options that were given, so that each function keeps its own default."""
    return {k: v for k in ("memory_limit", "threads") if (v := getattr(a, k, None)) is not None}


def _names(s: str | None) -> list[str] | None:
    """Names separated by semicolons (the names of the groups of accounts contain commas)."""
    return [x.strip() for x in s.split(";") if x.strip()] if s else None


def main(argv=None) -> None:
    a = _parser().parse_args(argv)
    s, t = a.step, _tuned(a)
    if s == "v1-markets":
        from . import records
        records.v1_market_tables(a.archive_dir, a.out_dir, **t)
    elif s == "v1-fees":
        from . import records
        records.v1_fee_markets(a.archive_dir, a.out, **t)
    elif s == "v1-trades":
        from . import records
        records.v1_trades(a.archive_dir, a.out_dir, **t)
    elif s == "v2-trades":
        from . import records
        records.v2_trades(a.tape_dir, a.conditions, a.out_dir, exclude_mk=a.exclude_mk, w0=a.w0,
                          w1=a.w1, **t)
    elif s == "v2-markets":
        from . import records
        records.v2_market_tables(a.out_dir, a.conditions, a.clob_tokens, tape_dir=a.tape_dir)
    elif s == "shared":
        from .pipeline import Record, shared_tables
        shared_tables(Record(a.record_dir, a.kind))
    elif s == "consolidate":
        from . import records
        records.consolidate(a.chunk_dir, a.out, **t)
    elif s == "positions":
        from . import positions
        positions.replay(a.trades, a.out_dir, **t)
    elif s == "signals":
        from . import signals
        where = {"all": "TRUE", "even": signals.EVEN_WEEKS, "odd": signals.ODD_WEEKS}[a.weeks]
        signals.account_signals(a.trades, a.out, where=where, **t)
    elif s == "anchors":
        from . import signals
        signals.anchors(a.trades, a.out, **t)
    elif s == "accounts":
        from . import classify
        classify.account_table(a.signals, a.out, int(a.k))
    elif s == "panel":
        from . import panel
        panel.build(a.class_dir, a.market_dir, a.acct, out=a.out, **t)
    elif s == "events":
        from . import events
        events.build(a.class_dir, a.market_dir, a.acct, a.out, a.mkid, t_end=a.t_end, **t)
    elif s == "events-past":
        from . import events
        events.add_past(a.ev, a.mk, a.mkid, a.out)
    elif s == "bets":
        from . import rounds
        rounds.bets(a.class_dir, a.rounds, a.acct, a.out)
    elif s == "certain":
        from . import classify
        classify.certain_list(a.record_dir, a.out)
    elif s == "classes":
        from . import classes
        classes.validate(a.record_dir, a.out_json, named=a.named, profiles=a.profiles,
                         codes=a.codes, addr_sample=a.addr_sample)
    elif s == "profiles":
        from . import classes
        classes.profiles_from_feeds(a.raw_dir, a.out_json)
    elif s == "test-panel":
        from . import panel
        panel.tests(a.panel_glob, a.acct_glob, a.mkid, a.out_json, lo=a.lo, hi=a.hi,
                    gap_mk=a.gap_mk, fee_mk=a.fee_mk, certain=a.certain)
    elif s == "test-twoway":
        from . import panel
        panel.twoway(a.panel_glob, a.acct_glob, a.mkid, a.out_json, lo=a.lo, hi=a.hi,
                     gap_mk=a.gap_mk, fee_mk=a.fee_mk)
    elif s == "test-events":
        from . import events
        events.tests(a.ev_glob, a.out_json, certain=a.certain,
                     only=_names(a.only), all_markets=a.all_markets)
    elif s == "test-cluster":
        from . import events
        events.cluster_check(a.ev_glob, a.out_json, only=_names(a.only))
    elif s == "test-rounds":
        from . import rounds
        rounds.tests(a.bets_glob, a.rounds, a.out_json, certain=a.certain)


if __name__ == "__main__":
    main()
