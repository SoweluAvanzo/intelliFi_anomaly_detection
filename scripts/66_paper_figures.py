#!/usr/bin/env python
"""The figures of the paper, drawn at print size from the recorded result files.

One PNG per panel, written to docs/paper/figures/ under the file names the manuscript includes. Every figure is
sized for the width it is printed at (a column of 3.5 in, half a column, or a third of the page), so the type is
7-8 pt on paper. No titles inside the plots: the caption and the text carry the reading.

Inputs (all produced by earlier scripts; nothing is recomputed from the tape here):
  docs/platform_wide.json, docs/v2_platform.json            taker profit and loss (scripts/27, 28)
  docs/fee_incidence_platform.json                          fee rate by trader volume, fee Lorenz curve (scripts/49)
  docs/taker_rebate_replay.json                             taker rebate tiers replayed (scripts/65)
  docs/rebate_tier_replay.json, docs/asar_rq3.json          maker rebate of the correctors (scripts/62, 59)
  data/parquet/asar/s1_wallet/                              realized profit by account and role (scripts/59)
  data/export/calibration_reliability_1d.csv                reliability curves (scripts/48)
  data/export/episode_dynamics_{v1,v2,p1,p2}.json           episodes (scripts/51)
  data/export/rq2_v2_{wallets,events,rebates}.parquet       correctors (scripts/47, 50)

The two small files of scripts/48 and 51 are also kept under docs/ and are read from there when data/export/ is
absent, so the first three figures, the reliability curve, the never-closed shares and the speed-by-volume figure
can be drawn from the repository alone. A figure whose inputs are absent is skipped and named.

  .venv/bin/python scripts/66_paper_figures.py
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt     # noqa: E402
import numpy as np                  # noqa: E402
import pandas as pd                 # noqa: E402

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import duckdb                                   # noqa: E402
from intellifi import config as _cfg            # noqa: E402

DOCS, EXP = REPO / "docs", _cfg.DATA_DIR / "export"
OUT = REPO / "docs" / "paper" / "figures"
BLUE, ORANGE, GREEN, RED, GREY = "#0072B2", "#E69F00", "#009E73", "#D55E00", "#8C8C8C"   # Okabe-Ito
INK, MUTE = "#222222", "#555555"


def _exp(name: str) -> Path:
    """A small result file: data/export/ when present, otherwise the copy kept under docs/."""
    return EXP / name if (EXP / name).exists() else DOCS / name
COL, HALF, THIRD = 3.5, 1.72, 2.3          # printed widths in inches
plt.rcParams.update({
    "font.size": 7.5, "axes.labelsize": 7.5, "xtick.labelsize": 7, "ytick.labelsize": 7, "legend.fontsize": 7,
    "axes.edgecolor": "#9a9a9a", "axes.linewidth": 0.6, "axes.grid": True, "grid.color": "#e6e6e6",
    "grid.linewidth": 0.5, "axes.axisbelow": True, "xtick.color": MUTE, "ytick.color": MUTE,
    "axes.labelcolor": INK, "text.color": INK, "axes.spines.top": False, "axes.spines.right": False,
    "xtick.major.width": 0.5, "ytick.major.width": 0.5, "xtick.major.size": 2.5, "ytick.major.size": 2.5,
    "lines.linewidth": 1.4, "figure.dpi": 150, "savefig.dpi": 600, "legend.frameon": False})


def _save(fig, name: str) -> None:
    fig.savefig(OUT / name, bbox_inches="tight", pad_inches=0.02)
    plt.close(fig)
    print("  wrote", name)


def _money(v: float) -> str:
    return f"{'+' if v > 0 else '−'}${abs(v):.1f}M"


def _lorenz(x):
    x = np.sort(np.asarray(x, float))
    x = x[x >= 0]
    return np.concatenate([[0], np.arange(1, len(x) + 1) / len(x)]), np.concatenate([[0], np.cumsum(x) / x.sum()])


def fig_taker_pnl():
    v1 = json.loads((DOCS / "platform_wide.json").read_text())["aggregate_taker_pnl"]
    g = json.loads((DOCS / "v2_platform.json").read_text())["aggregate_taker_pnl"]
    vals = [v1["total_pnl_usdc"] / 1e6, g["gross_pnl_usdc"] / 1e6, -g["total_taker_fee_usdc"] / 1e6, g["net_pnl_usdc"] / 1e6]
    labels = ["V1", "V2\nbefore fees", "V2\nfees paid", "V2\nafter fees"]
    fig, ax = plt.subplots(figsize=(COL, 1.8))
    ax.bar(range(4), vals, width=0.62, color=[BLUE, ORANGE, ORANGE, ORANGE])
    ax.axhline(0, color=INK, lw=0.6)
    for i, v in enumerate(vals):
        ax.text(i, v + (5 if v >= 0 else -5), _money(v), ha="center", va="bottom" if v >= 0 else "top", fontsize=7)
    ax.set_xticks(range(4)); ax.set_xticklabels(labels)
    ax.set_ylim(min(vals) * 1.17, max(vals) + 28)
    ax.set_ylabel("takers' profit and loss\n(USD millions)")
    ax.grid(axis="x", visible=False)
    _save(fig, "rq1_taker_economics.png")


def fig_fee_rate_by_decile():
    d = json.loads((DOCS / "fee_incidence_platform.json").read_text())
    x = [r["sz"] for r in d["platform"]["by_size"]]
    allm = [r["eff_rate_pct"] for r in d["platform"]["by_size"]]
    fam = [r["eff_rate_pct"] for r in d["negrisk"]["by_size"]]
    fig, ax = plt.subplots(figsize=(COL, 1.95))
    ax.plot(x, allm, color=BLUE, marker="o", ms=3.2, label="all V2 markets")
    ax.plot(x, fam, color=ORANGE, marker="s", ms=2.8, ls=(0, (4, 2)), label="multi-outcome families")
    tr = DOCS / "taker_rebate_replay.json"
    if tr.exists():        # the taker rebate reaches the two largest deciles only; mark the one it moves
        net = [r["net_rate_pct"] for r in json.loads(tr.read_text())["by_volume_decile"]]
        ax.plot([x[-1]], [net[-1]], ls="none", marker="o", ms=4.2, mfc="white", mec=BLUE, mew=1.0,
                label="largest decile, net of taker rebate (modeled)")
        ax.annotate(f"{net[-1]:.2f}%", (x[-1], net[-1]), textcoords="offset points", xytext=(5, -3), fontsize=7, color=BLUE)
    ax.annotate(f"{allm[0]:.2f}%", (x[0], allm[0]), textcoords="offset points", xytext=(-4, -2), fontsize=7, color=BLUE, ha="right")
    ax.annotate(f"{allm[-1]:.2f}%", (x[-1], allm[-1]), textcoords="offset points", xytext=(5, -1), fontsize=7, color=BLUE)
    ax.set_xticks(x); ax.set_xlim(-0.35, 11.25); ax.set_ylim(0, max(fam) * 1.22)
    ax.set_xlabel("decile of trader volume (1 = smallest, 10 = largest)")
    ax.set_ylabel("fee rate (% of value traded)")
    ax.legend(loc="lower left", handlelength=2.6)
    _save(fig, "fig_incidence_regressivity.png")


def fig_fee_lorenz():
    p = json.loads((DOCS / "fee_incidence_platform.json").read_text())["platform"]
    lx, ly = [0] + [q["x"] for q in p["lorenz"]], [0] + [q["y"] for q in p["lorenz"]]
    top1 = float(p["concentration"]["top1pct_fee_share"])
    fig, ax = plt.subplots(figsize=(COL, 1.85))
    ax.plot([0, 1], [0, 1], color=GREY, lw=0.8, ls=(0, (4, 2)), label="equal payments")
    ax.plot(lx, ly, color=BLUE, label="fees paid")
    ax.annotate(f"top 1% of payers:\n{top1:.0f}% of fees", (0.99, 1 - top1 / 100), textcoords="offset points",
                xytext=(-78, 14), fontsize=7, arrowprops=dict(arrowstyle="-", color=MUTE, lw=0.5))
    ax.set_xlim(0, 1.005); ax.set_ylim(0, 1.005)
    ax.set_xlabel("cumulative share of fee payers (smallest first)")
    ax.set_ylabel("cumulative share of fees")
    ax.legend(loc="upper left")
    _save(fig, "fig_incidence_concentration.png")


def corrector_accounts() -> dict:
    """Realized profit of the correctors by role (valued at resolution), fees paid, and the two modeled rebates."""
    con = duckdb.connect(); con.execute("PRAGMA memory_limit='2GB'")
    s1 = (_cfg.PARQUET_DIR / "asar" / "s1_wallet" / "*.parquet").as_posix()
    r = con.execute(f"""WITH k AS (SELECT lower(wallet) w FROM '{(EXP / 'rq2_v2_rebates.parquet').as_posix()}')
        SELECT s.is_tk, sum(s.own_pnl) pnl, sum(s.fee_paid) fee FROM read_parquet('{s1}') s JOIN k ON lower(s.wallet) = k.w
        GROUP BY 1""").df().set_index("is_tk")
    out = {"taker_pnl": float(r.loc[True, "pnl"]), "maker_pnl": float(r.loc[False, "pnl"]), "fees": float(r.loc[True, "fee"]),
           "maker_rebate": float(json.loads((DOCS / "rebate_tier_replay.json").read_text())["rq2_correctors"]["whole_sample"]["pool_usdc"])}
    tr = DOCS / "taker_rebate_replay.json"
    out["taker_rebate"] = float(json.loads(tr.read_text())["rq2_correctors"]["taker_rebate"]) if tr.exists() else None
    return out


def fig_corrector_accounts():
    a = corrector_accounts()
    items = [("takers'\nprofit", a["taker_pnl"], BLUE, None), ("makers'\nprofit", a["maker_pnl"], BLUE, None),
             ("taker\nfees", -a["fees"], RED, None), ("maker\nrebate", a["maker_rebate"], GREEN, None)]
    if a["taker_rebate"] is not None:
        items.append(("taker\nrebate", a["taker_rebate"], GREEN, "////"))
    items.append(("net", sum(v for _, v, _, _ in items), GREY, None))
    fig, ax = plt.subplots(figsize=(COL, 1.95))
    run, M = 0.0, 1e6
    for i, (lab, v, c, hatch) in enumerate(items):
        base = 0.0 if lab == "net" else run
        ax.bar(i, v / M, bottom=base / M, width=0.62, color=c if hatch is None else "white", edgecolor=c, hatch=hatch, linewidth=0.8)
        top = base + v
        up = v >= 0
        ax.text(i, (max(base, top) / M + 1.0) if up else (min(base, top) / M - 1.0),
                f"{'+' if up else '−'}{abs(v) / M:.1f}", ha="center", va="bottom" if up else "top", fontsize=7)
        if lab != "net":
            run = top
            ax.plot([i + 0.31, i + 0.69], [run / M, run / M], color=MUTE, lw=0.5)
        if lab == "maker\nrebate" and a["taker_rebate"] is not None:
            ax.text(i + 0.40, run / M - 1.6, f"{'+' if run >= 0 else '−'}{abs(run) / M:.1f} before\nthe taker rebate", ha="left", va="top",
                    fontsize=6.5, color=MUTE)
    ax.axhline(0, color=INK, lw=0.6)
    ax.set_xticks(range(len(items))); ax.set_xticklabels([l for l, _, _, _ in items])
    lo, hi = ax.get_ylim(); ax.set_ylim(lo - 0.12 * (hi - lo), hi + 0.10 * (hi - lo))
    ax.set_ylabel("USD millions"); ax.grid(axis="x", visible=False)
    _save(fig, "rq3_lp_economics.png")
    return a


def fig_reliability():
    df = pd.read_csv(_exp("calibration_reliability_1d.csv"))
    fig, ax = plt.subplots(figsize=(HALF, 1.6))
    ax.plot([0, 1], [0, 1], color=GREY, lw=0.7, ls=(0, (4, 2)))
    for era, lab, c, mk in [("v1 pre-fee", "V1", BLUE, "o"), ("v2 fee", "V2", ORANGE, "s")]:
        d = df[df.era == era].sort_values("bucket")
        ax.plot(d.bucket, d.empirical, color=c, marker=mk, ms=2.4, lw=1.0, label=lab)
    ax.set_xlim(-0.03, 1.03); ax.set_ylim(-0.03, 1.03)
    ax.set_xticks([0, 0.5, 1]); ax.set_yticks([0, 0.5, 1])
    ax.set_xlabel("price one day before close"); ax.set_ylabel("realized frequency")
    ax.legend(loc="upper left", handlelength=1.6)
    _save(fig, "rq2_reliability.png")


def fig_never_closed():
    keys = [("unconverged_rate_count", "by\ncount"), ("unconverged_rate_peak_weighted", "by gap\nsize"),
            ("unconverged_rate_volume_weighted", "by\nvolume")]
    ed = {e: json.loads(_exp(f"episode_dynamics_{e}.json").read_text())["volume_weighting"] for e in ("v1", "v2")}
    fig, ax = plt.subplots(figsize=(HALF, 1.6))
    w = 0.36
    for j, (e, lab, c) in enumerate([("v1", "V1", BLUE), ("v2", "V2", ORANGE)]):
        vals = [100 * ed[e][k] for k, _ in keys]
        xs = np.arange(3) + (j - 0.5) * w
        ax.bar(xs, vals, w * 0.92, color=c, label=lab)
        for xi, v in zip(xs, vals):
            small = v < 1
            ax.text(xi + (0.0 if not small else (-0.07 if j == 0 else 0.07)), v + (0.35 if not small else (0.35 if j == 0 else 1.6)),
                    f"{v:.1f}" if not small else f"{v:.2f}", ha="center", va="bottom", fontsize=6)
    ax.set_xticks(range(3)); ax.set_xticklabels([l for _, l in keys])
    ax.set_ylim(0, 23.5); ax.set_ylabel("never closed (%)")
    ax.grid(axis="x", visible=False); ax.legend(loc="upper right", handlelength=1.2)
    _save(fig, "rq2_unconverged_rate.png")


def fig_speed_by_volume():
    fig, ax = plt.subplots(figsize=(COL, 1.9))
    for tag, lab, c, mk in [("p1", "P1", BLUE, "o"), ("p2", "P2", GREEN, "^"), ("v2", "P3", ORANGE, "s")]:
        r = json.loads(_exp(f"episode_dynamics_{tag}.json").read_text())["duration_vs_volume"]
        d = r["by_volume_decile"]
        ax.plot([q["med_vol"] for q in d], [q["med_dur_min"] for q in d], color=c, marker=mk, ms=3,
                label=f"{lab}  (β = {r['overall']['beta_logvol']:.2f})".replace("-", "−"))
    ax.set_xscale("log"); ax.set_yscale("log")
    ax.set_xlabel("family volume (USD)"); ax.set_ylabel("median correction time (min)")
    ax.legend(loc="upper right")
    _save(fig, "fig4_gradient_3p.png")


def fig_corrector_profile():
    W = pd.read_parquet(EXP / "rq2_v2_wallets.parquet", columns=["ep_wins", "vol"])
    fx, fy = _lorenz(W.ep_wins.fillna(0))
    fig, ax = plt.subplots(figsize=(THIRD, 1.8))
    ax.plot([0, 1], [0, 1], color=GREY, lw=0.7, ls=(0, (4, 2)), label="equal shares")
    ax.plot(fx, fy, color=BLUE, label="episodes closed")
    ax.set_xlim(0, 1.005); ax.set_ylim(0, 1.005)
    ax.set_xlabel("share of accounts (least active first)"); ax.set_ylabel("share of episodes closed")
    ax.legend(loc="upper left")
    _save(fig, "rq2_fingerprint_concentration.png")

    d = W[(W.ep_wins > 0) & (W.vol > 0)]
    fig, ax = plt.subplots(figsize=(THIRD, 1.8))
    ax.scatter(d.vol, d.ep_wins, s=1.6, alpha=0.25, color=BLUE, edgecolors="none", rasterized=True)
    ax.set_xscale("log"); ax.set_yscale("log")
    ax.set_xlabel("volume traded as taker (USD)"); ax.set_ylabel("episodes closed")
    _save(fig, "rq2_fingerprint_distinctness.png")

    ev = pd.read_parquet(EXP / "rq2_v2_events.parquet").dropna(subset=["top_wid"])
    tmid = ev.start.median()
    h1 = ev[ev.start < tmid].groupby("top_wid").size().rename("w1")
    h2 = ev[ev.start >= tmid].groupby("top_wid").size().rename("w2")
    P = pd.concat([h1, h2], axis=1).fillna(0); b = P[(P.w1 > 0) & (P.w2 > 0)]
    fig, ax = plt.subplots(figsize=(THIRD, 1.8))
    m = float(max(b.w1.max(), b.w2.max()))
    ax.plot([1, m], [1, m], color=GREY, lw=0.7, ls=(0, (4, 2)))
    ax.scatter(b.w1, b.w2, s=2.2, alpha=0.3, color=BLUE, edgecolors="none", rasterized=True)
    ax.set_xscale("log"); ax.set_yscale("log")
    ax.set_xlabel("episodes, first half"); ax.set_ylabel("episodes, second half")
    _save(fig, "rq2_fingerprint_persistence.png")


def main() -> int:
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    for f in (fig_taker_pnl, fig_fee_rate_by_decile, fig_fee_lorenz, fig_corrector_accounts, fig_reliability, fig_never_closed,
              fig_speed_by_volume, fig_corrector_profile):
        try:
            a = f()
        except (FileNotFoundError, duckdb.IOException) as e:
            print(f"  skipped {f.__name__}: input not found ({str(e).splitlines()[0][:140]})")
            continue
        if f is fig_corrector_accounts:
            print("  corrector accounts:", {k: (round(v / 1e6, 2) if v is not None else None) for k, v in a.items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
