# Exhibits and the scripts that produce them

Each figure and table of the study is listed here with the script that computes it and the files it reads.
Paths are relative to the repository root. Files under `docs/` are tracked result files. Files under `data/`
are intermediate data written by the scripts; they are not in the repository. `REPLICATE.md` says which of
them can be downloaded and gives the order in which to run the scripts.

Six of the ten figure panels and both tables can be checked with the repository alone. `docs/` keeps copies
of the small files they need: `fee_did.json`, `episode_dynamics_{v1,v2,p1,p2}.json`,
`calibration_reliability_1d.csv` and `calibration_era_decomposition.csv`. `scripts/66_paper_figures.py` reads
these copies when `data/export/` is absent, and skips and names the panels whose inputs are missing.

Two records are used throughout. V1 is the public archive of the first-generation exchange
(arXiv:2606.04217). V2 is the record of the second-generation exchange, crawled from its `OrderFilled`
logs by `scripts/10_fetch_v2_tape.py`. On V2 a log entry is identified by `(tx_hash, evt_index)`, only the
two exchange contracts `v2_a` and `v2_b` are kept, and value traded and fees are read from the entries that
describe a taker's order as a whole.

## Figures

All figures are drawn by `scripts/66_paper_figures.py`, which writes one PNG per panel to
`docs/paper/figures/`. It reads result files and recomputes nothing from the trade records, except the
totals of Fig. 4, which it sums from a per-account table.

`docs/fee_incidence_platform.json`, the source of Figs. 2 and 3, is computed without removing duplicate log
entries, so its dollar totals are about 2% above those of the deduplicated record. The fee rates and fee
shares quoted from it are the same, at the precision quoted, when duplicates are removed; the largest
difference in a point of Fig. 2 is 0.03 percentage points. The whole-record values of both figures can be
checked by summing `data/parquet/asar/s9_takerday_fee/`, which is deduplicated, over each account.

| Figure | Shows | Reads | Written by |
|---|---|---|---|
| 1 | Aggregate profit and loss of takers on V1 and V2, before and after fees | `docs/platform_wide.json`, `docs/v2_platform.json` | `scripts/27_platform_wide.py`, `scripts/28_v2_platform.py` |
| 2 | Fee paid as a share of value traded, by decile of trader volume; largest decile net of the taker rebate | `docs/fee_incidence_platform.json`, `docs/taker_rebate_replay.json` | `scripts/49_fee_incidence.py`, `scripts/65_taker_rebate_replay.py` |
| 3 | Lorenz curve of fees paid | `docs/fee_incidence_platform.json` | `scripts/49_fee_incidence.py` |
| 4 | Profit, fees and rebates of the accounts that correct prices | `data/parquet/asar/s1_wallet/`, `data/export/rq2_v2_rebates.parquet`, `docs/rebate_tier_replay.json`, `docs/taker_rebate_replay.json` | `scripts/58_asar_extract.py`, `scripts/50_maker_rebate.py`, `scripts/62_rebate_tier_replay.py`, `scripts/65_taker_rebate_replay.py` |
| 5, left | Realized frequency against price one day before the close | `data/export/calibration_reliability_1d.csv` | `scripts/48_fee_calibration.py` |
| 5, right | Share of mispricing episodes that never close | `data/export/episode_dynamics_v1.json`, `data/export/episode_dynamics_v2.json` | `scripts/51_episode_dynamics.py` |
| 6 | Median correction time against family volume in three periods | `data/export/episode_dynamics_p1.json`, `_p2.json`, `_v2.json` | `scripts/51_episode_dynamics.py` |
| 7 | Concentration, distinctness and persistence of the accounts that correct prices | `data/export/rq2_v2_wallets.parquet`, `data/export/rq2_v2_events.parquet` | `scripts/47_negrisk_correction.py` |

## Tables

| Table | Shows | Result file | Written by |
|---|---|---|---|
| I | Regressions of log correction time on an indicator for the fee being active, with the placebo and the count of families observed with and without the fee | `data/export/fee_did.json`, copy in `docs/fee_did.json` | `scripts/52_fee_did.py`, `src/intellifi/fee_did.py` |
| II, volume tiers | Makers paid and rebate under the tier schedule of 20 November 2026 | `docs/rebate_tier_replay.json` | `scripts/62_rebate_tier_replay.py`, `src/intellifi/rebate.py` |
| II, adjusted rebate | Scores, their stability, the cost of raising one's own score, the share of the pool moved | `docs/asar_rq3.json`, `docs/asar_rq3_repaired.json` | `scripts/58_asar_extract.py` to `scripts/61_asar_repaired_rule.py`, `src/intellifi/asar.py` |
| II, fee exemption | Fees waived on corrective trades and who receives the waiver | `docs/corrective_trade_fees.json` | `scripts/63_corrective_trade_fees.py`, `src/intellifi/correction.py` |
| II, fee exemption with budget | How cheaply a gap can be opened, the fees exposed to abuse, the waiver under the budget | `docs/exemption_abuse_test.json` | `scripts/64_exemption_abuse_test.py`, `src/intellifi/exemption.py` |

## Statistics quoted in the text

| Topic | Result file | Written by |
|---|---|---|
| Taker profit and loss and concentration of profit, V1 | `docs/platform_wide.json`, `docs/concentration.json` | `scripts/27_platform_wide.py`, `scripts/30_concentration.py` |
| Taker profit and loss, fees paid and concentration of profit, V2 | `docs/v2_platform.json` | `scripts/28_v2_platform.py` |
| Test of skill by random sign flips, and persistence of profit between two halves of the record | `docs/skill_signflip.json`, `docs/skill_signflip_v2.json` | `scripts/31_skill_signflip.py`, `scripts/53_skill_signflip_v2.py` |
| Fee rates by category, read from the record | `docs/gate1_fee_audit_repro.json` | `scripts/41_fee_rate_audit.py` |
| Fee as a share of value traded, by price and by trader volume; concentration of fees | `docs/fee_incidence_platform.json` | `scripts/49_fee_incidence.py`, `src/intellifi/incidence.py` |
| Taker rebate under the published tiers | `docs/taker_rebate_replay.json` | `scripts/65_taker_rebate_replay.py`, `src/intellifi/rebate.py` |
| Maker rebate under the daily pools, with the dated rates | `docs/rebate_tier_replay.json`, `data/export/rq2_v2_rebates.parquet` | `scripts/62_rebate_tier_replay.py`, `scripts/50_maker_rebate.py` |
| Trading with oneself | `docs/self_dealing.json`, `docs/selfmatch_reconcile.json` | `scripts/42_self_dealing.py`, `scripts/43_selfmatch_reconcile.py` |
| Price move after a maker's fill | `docs/maker_markout.json` | `scripts/40_maker_markout.py` |
| Calibration and the decomposition of the Brier score | `data/export/calibration_reliability_1d.csv`, `data/export/calibration_era_decomposition.csv` | `scripts/48_fee_calibration.py`, `src/intellifi/fee_calibration.py` |
| Families, gaps, episodes and the accounts that close them | `data/parquet/negrisk_v2/fills.parquet`, `data/export/rq2_v2_*.parquet` | `scripts/46_build_negrisk_fills.py`, `scripts/47_negrisk_correction.py`, `src/intellifi/correction.py` |
| Correction time against volume, episodes never closed, the three periods | `data/export/episode_dynamics_*.json` | `scripts/51_episode_dynamics.py`, `src/intellifi/episode_dynamics.py` |

The before-fee concentration of profit on V2 is the field `gross_pnl_gini_positive` of `scripts/28_v2_platform.py`;
the tracked `docs/v2_platform.json` predates that field and holds the after-fee value only.

The remaining statistics are aggregations of the files above. `scripts/67_text_statistics.py` computes them and
writes `docs/text_statistics.json`, one entry per block:

| Entry | Statistic | Reads |
|---|---|---|
| `fee_status_at_migration` | Markets traded on both exchanges, by fee status on each; those without a fee on V1 after 30 March 2026 and with a fee on V2 | `data/parquet/negrisk_v1/fills.parquet`, `data/parquet/negrisk_v2/fills.parquet` |
| `v1_fee_share_2026` | Share of V1 family trading that carried a fee, by part of early 2026 | `data/parquet/negrisk_v1/fills.parquet` |
| `slope_by_subperiod` | Slope of log correction time on log family volume by half-year, quarter and month | `data/export/episode_dynamics_{p1,p2,v2}_episodes.parquet` |
| `sports_rate_by_day` | Fee charged per unit of p(1-p)s in sports markets around 10 July 2026 | `data/parquet/asar/s9_takerday_fee/` |
| `calibration_week_markets` | Number of markets open at least seven days and their Brier decomposition one day before the close | `data/export/price_series_v1.parquet`, `data/export/price_series_rq1.parquet` |
| `maker_rebate_correctors` | Spread of the modeled maker rebate over the accounts that close episodes; their taker share of own volume | `data/parquet/asar/s8_makerday_fee/`, `data/export/rq2_v2_rebates.parquet` |
| `corrector_overlap` | Accounts that close episodes on both exchanges and the episodes they close | `data/export/rq2_v1_wallets.parquet`, `data/export/rq2_v2_wallets.parquet` |
| `correctors_by_role` | Profit before fees, volume and fees of those accounts as takers and as makers, against all accounts | `data/parquet/asar/s1_wallet/`, `data/export/rq2_v2_rebates.parquet` |
| `episode_frequency` | Closed episodes per day and per active family-day, by category | `data/export/episode_dynamics_v1.json`, `data/export/episode_dynamics_v2.json` |

## Tests

The files in `tests/` check the rebate rules, the adjusted-rebate score and the exemption on small hand-built
inputs.
