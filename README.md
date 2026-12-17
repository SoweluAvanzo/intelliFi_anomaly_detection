# Polymarket trade record and fee analysis

Code, documentation and result files for a study of the trading fee that Polymarket introduced in 2026.

Polymarket is a prediction market on the Polygon blockchain. People trade shares of the outcomes of
real-world events; a share pays \$1 if its outcome happens and \$0 otherwise, so its price, a number
between 0 and 1, reads as the market's probability of the event. Trades settle on a public blockchain,
and this project reconstructs the complete trade record with the buyer and the seller of every trade,
which the venue's public feed does not give.

## Where to find things

| To | Go to |
|---|---|
| Find the script and the files behind a figure, a table or a number quoted in the text | `docs/EXHIBITS.md` |
| Read the recorded results | `docs/*.json`; the statistics quoted in the text are in `docs/text_statistics.json` |
| Read the analysis code | `src/intellifi/` is the library, `scripts/` holds one thin script per step, `tests/` the unit tests |
| Redraw the figures | `python scripts/66_paper_figures.py`; six of the ten panels need nothing but this repository |
| Download the data and re-run the analysis | `REPLICATE.md` |
| Look up a table or a column of the data | `docs/DATA_DICTIONARY.md` |
| See how each result file is derived | `docs/DERIVATIONS.md` |
| Run the tests | `pip install -e .[dev]`, then `pytest tests/` |

## The study and its code

The fee is charged to the taker, the trader who accepts a resting order. Part of it is returned as a
rebate to the maker, the trader who posted that order. The study asks three questions about this fee.
Scripts are numbered in the order they were written; the ones behind the exhibits are listed here.

| Question | Scripts | Library modules |
|---|---|---|
| Who pays the fee and who receives the rebates | 27, 28, 30, 31 and 53 for profit and its concentration; 41 for the fee rates; 49 for the fee by trader volume and by price; 62 and 65 for the maker and taker rebates | `incidence.py`, `rebate.py` |
| Who keeps prices accurate | 38 and 48 for calibration; 46 and 47 for price gaps in multi-outcome families and the accounts that close them; 50 for the rebates of those accounts; 51 and 52 for the time a gap takes to close and the fee regressions | `price_series.py`, `fee_calibration.py`, `correction.py`, `episode_dynamics.py`, `fee_did.py` |
| How a fee could reward those accounts | 62 for volume tiers; 58 to 61 for a rebate adjusted for adverse selection; 63 and 64 for a fee exemption on corrective trades, without and with a budget | `rebate.py`, `asar.py`, `correction.py`, `exemption.py` |

`scripts/66_paper_figures.py` draws the figures from the result files and `scripts/67_text_statistics.py`
computes the remaining quoted statistics. `REPLICATE.md` gives the order in which to run the scripts.

The rest of the repository is earlier work on the same data and is not needed to check the study:

- `scripts/01` to `scripts/26`, `scripts/atlas/`, `notebooks/`, `PROJECT_OVERVIEW.md`, `REPRODUCING.md`, the two
  specification files and the project description at the root belong to a first stage that screened a
  sample of markets for patterns consistent with manipulation. Its results are null.
- `scripts/32` to `scripts/45` are earlier analyses of the same fee: maker profit, account types,
  self-trading, the price move after a fill. Their result files are under `docs/`, and
  `docs/EXHIBITS.md` cites the ones the study uses.
- `airflow/`, `deploy/`, `scripts/run_*.sh` and `scripts/upload_*.sh` collect the data and orchestrate
  long runs.

## The git repository and the data share

The same material is distributed two ways, with different layouts:

- **The git repository** holds the code and the documentation. The pipeline is in `src/intellifi/` and
  `scripts/`; the documentation and the result files are under `docs/`. The bulk data is not in git.
- **The data share** is the download described in `REPLICATE.md`, about 83 GiB: a ready-to-run bundle with
  `polymarket_code.tar.gz` (this repository), `results_json/` (the result files of `docs/`),
  `csv_bundle/` and `data/`.

### Layout of the data share

```
polymarket-dataset/
├── REPLICATE.md                        ← download and reproduction guide
├── README.md                           ← this file
├── DATA_DICTIONARY.md                  ← every store, every column, with units and gotchas
├── polymarket_code.tar.gz              ← the pipeline (src/, scripts/, docs/, tests/)
├── results_json/                       ← result files                  (git repo: docs/*.json)
├── csv_bundle/                         ← human-readable CSV subset of the first-stage corpus
└── data/                               ← the analysis-ready data, read directly by the code
    ├── parquet/
    │   ├── tape_v2/                     ← V2 on-chain trade record: ~697M fills, Apr–Aug 2026 (47 GB)
    │   ├── negrisk_v1/  negrisk_v2/     ← fills of multi-outcome families, both generations (scripts/46)
    │   ├── asar/                        ← per-account stores of scripts 58, 62 and 65
    │   ├── ctf_v2_conditions.parquet    ← V2 winner and resolution registry
    │   ├── ctf_resolutions_corpus.parquet ← corpus-wide resolutions
    │   ├── clob_markets/                ← token → market map and category tags
    │   ├── gamma_v2/                    ← V2 market metadata
    │   ├── neg_risk_families/           ← membership of multi-outcome families
    │   ├── onchain_transfers/           ← USDC and ERC-1155 transfers for the universe wallets
    │   ├── wallet_fills/                ← per-wallet V2 fill histories
    │   ├── entity/                      ← account-type classification
    │   └── markets/ trades/ holders/ universe.parquet  ← first-stage feed corpus
    ├── export/                          ← intermediate files of scripts 38, 47, 48, 50, 51, 52
    └── external/
        └── polymarket_v1/               ← public Polymarket-v1 archive (24 GB)
```

## The two trade records

- **V1 archive** (`data/external/polymarket_v1/`): the first-generation exchange, ~746M fills, Nov 2022
  to Apr 2026, about 24 GB. A fill is one executed trade. Every market in it has resolved, so realized
  profit and loss can be computed. It is a public CC-BY dataset, *Qin & Yang (2026), "Polymarket-v1
  Database," arXiv:2606.04217*, and can be fetched again from its source. The code loads it through
  `src/intellifi/archive.py::register_archive_views` (see `docs/DATA_DICTIONARY.md` §7).
- **V2 tape** (`data/parquet/tape_v2/`): the second-generation exchange, ~697M fills, Apr to Aug 2026,
  47 GB, reconstructed here from the exchange's on-chain event logs.

Recurring vocabulary, with full definitions in `docs/DATA_DICTIONARY.md`: **CLOB** is the central limit
order book that matches trades; **CTF** is the Conditional Tokens Framework, the on-chain contracts that
mint and settle the outcome shares; **UMA** is the oracle that reports each market's real-world outcome;
a **negRisk family** is a group of mutually exclusive outcomes whose prices should sum to 1; the
**universe** is the subset of wallets selected in the first stage for on-chain enrichment.

## How to read the data

Parquet is the working format and every tool reads it directly. Use **pyarrow ≥ 15**: the files are
written with pyarrow 24, and older builds fail with a "Repetition level histogram size mismatch".

```python
import pandas as pd, duckdb, polars as pl

# pandas
df = pd.read_parquet("parquet/ctf_v2_conditions.parquet")

# DuckDB over a whole store (globs, no load): best for the big tape
duckdb.sql("SELECT exchange, count(*) FROM 'parquet/tape_v2/**/*.parquet' GROUP BY 1").show()

# polars lazy
pl.scan_parquet("parquet/clob_markets/*.parquet").head().collect()
```

## Four things to know before you compute

Full detail is in `docs/DATA_DICTIONARY.md`.

- **Deduplicate the V2 tape by `(tx_hash, evt_index)`.** The resumable crawl can write a fill into more
  than one chunk file: `QUALIFY row_number() OVER (PARTITION BY tx_hash, evt_index) = 1`. Keep only the
  two exchange contracts, `exchange IN ('v2_a', 'v2_b')`.
- **`price` is a probability in [0, 1]**, in USDC per share; `shares = usdc / price`; a winning share
  redeems for \$1.
- **The taker fee** sits on the `is_taker_order = TRUE` rows of the V2 tape and on the maker-fill row of
  the V1 archive. Profit and loss is read from the maker-fill rows. Maker and taker are the two sides of
  the same fill, so their profits sum to zero before fees.
- **`volume` fields are share volumes, not USDC.** Use `closed_time` / `resolved_ts_utc` for the actual
  close of trading, never the scheduled `end_date` / `close_at`.

## Running the pipeline

The engine is DuckDB and pandas over Parquet. Analyses are deterministic given the stores. Scans of a
whole trade record need a memory limit and are bucketed by wallet or by block range; `REPLICATE.md`
shows how to launch them. Three optional pieces are not needed for the study: a PySpark version of the
markout computation (`docs/SPARK_MARKOUT.md`), Airflow definitions that orchestrate the same scripts
(`docs/AIRFLOW.md`), and the first-stage feed pipeline (`REPRODUCING.md`).
