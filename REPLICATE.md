# Replication guide

> This guide describes the **data share** (the downloadable bundle). In the git repository the
> pipeline is already in `src/` + `scripts/`, the docs and the result JSONs are under `docs/`, and only
> the bulk `data/` needs downloading — see `README.md` for the repo-vs-share layout.

This dataset is self-contained: **code + data + documentation + result artifacts**. Every headline
number in the `results_json/` artifacts is produced by one script in
`polymarket_code.tar.gz`, reading the parquet stores under `data/`. After download, the folder is a
ready-to-run repository — no path configuration is needed.

This guide has two parts: **(1) downloading the dataset**, and **(2) running the analyses to
reproduce the results**.

---

## Contents of the share
```
polymarket-dataset/
├── REPLICATE.md                        ← this guide
├── README.md                           ← dataset orientation
├── DATA_DICTIONARY.md                  ← every table and column, with units and gotchas
├── polymarket_code.tar.gz              ← the full pipeline (src/, scripts/, docs/, tests/)
├── results_json/                       ← the headline result artifacts (git repo keeps these as docs/*.json)
├── csv_bundle/                         ← a human-readable CSV subset of the Stage I corpus
└── data/                               ← the analysis data (read directly by the code)
    ├── parquet/
    │   ├── tape_v2/                     ← v2 on-chain tape: ~697M OrderFilled fills, Apr–Aug 2026 (47 GB)
    │   ├── negrisk_v1/  negrisk_v2/     ← fills of multi-outcome families, both generations (7 GB)
    │   ├── asar/                        ← per-account stores of scripts 58, 62 and 65 (1.8 GB)
    │   ├── ctf_v2_conditions.parquet   ← v2 winner / resolution registry
    │   ├── ctf_resolutions_corpus.parquet
    │   ├── clob_markets/               ← token → market join + category tags
    │   ├── gamma_v2/                    ← v2 market metadata
    │   ├── neg_risk_families/           ← negRisk family membership
    │   ├── onchain_transfers/           ← USDC + ERC-1155 transfers for the universe wallets
    │   ├── wallet_fills/                ← per-wallet v2 fill histories
    │   ├── entity/                      ← account-type classification (EOA / proxy / Gnosis Safe)
    │   └── markets/ trades/ holders/ universe.parquet   ← Stage I feed corpus
    ├── export/                          ← intermediate files of scripts 38, 47, 48, 50, 51, 52 (3 GB)
    └── external/
        └── polymarket_v1/              ← public Polymarket-v1 archive, ~746M maker fills (24 GB)
```

---

## 1. Downloading the dataset

The dataset lives in a **public** Cloudflare R2 bucket named `polymarket-dataset`. No credentials
are needed; egress is free.

### Public access (no credentials) — recommended
Every object is downloadable over plain HTTPS from the bucket's public base URL:

```
https://pub-2b6130581d1046399accd7722dc68ef5.r2.dev
```

`MANIFEST.txt` at that base lists every object key. Grab individual files with `curl`, or pull the
whole dataset with rclone's HTTP backend driven by the manifest (resumable; no keys, no listing):

```bash
BASE=https://pub-2b6130581d1046399accd7722dc68ef5.r2.dev
curl -O "$BASE/polymarket_code.tar.gz"             # the full pipeline (~2 MB)
curl -O "$BASE/results_json/maker_markout.json"    # a single result artifact
curl -O "$BASE/MANIFEST.txt"                        # the list of every object key

# whole dataset (~83 GiB), resumable, no credentials:
rclone copy -P --transfers=16 --http-url "$BASE" :http: ./polymarket-dataset --files-from MANIFEST.txt
# or only part of it, e.g. everything except the 47 GB v2 tape:
grep -v '^data/parquet/tape_v2/' MANIFEST.txt > small.txt
rclone copy -P --transfers=16 --http-url "$BASE" :http: ./polymarket-dataset --files-from small.txt
```

### Alternative: S3-style credentials
For tooling that prefers the S3 API (native directory listing), the bucket is also reachable with an
**Access Key ID**, a **Secret Access Key**, and an **endpoint** of the form
`https://<ACCOUNT_ID>.r2.cloudflarestorage.com`.

### Install rclone (version 1.64 or newer)
```bash
# any of:
curl https://rclone.org/install.sh | sudo bash      # latest, recommended
# or a distro package if it is recent enough:  sudo apt install rclone
rclone version                                       # confirm >= 1.64
```

### Configure the remote
```bash
rclone config
#  n) New remote
#  name>              r2
#  Storage>           s3
#  provider>          Cloudflare
#  env_auth>          false
#  access_key_id>     <the provided Access Key ID>
#  secret_access_key> <the provided Secret Access Key>
#  region>            auto
#  endpoint>          https://<ACCOUNT_ID>.r2.cloudflarestorage.com
#  (accept defaults for the rest; Edit advanced config? n; Keep this remote? y; then q)
rclone lsf r2:polymarket-dataset          # should list the folders above
```

Alternatively, skip the interactive step and drive rclone directly from the API key with environment
variables (nothing is written to a config file — useful on a server or in a script):
```bash
export RCLONE_CONFIG_R2_TYPE=s3
export RCLONE_CONFIG_R2_PROVIDER=Cloudflare
export RCLONE_CONFIG_R2_ACCESS_KEY_ID=<the provided Access Key ID>
export RCLONE_CONFIG_R2_SECRET_ACCESS_KEY=<the provided Secret Access Key>
export RCLONE_CONFIG_R2_ENDPOINT=https://<ACCOUNT_ID>.r2.cloudflarestorage.com
export RCLONE_CONFIG_R2_REGION=auto
rclone lsf r2:polymarket-dataset          # same remote name "r2:", now backed by the env vars
```

### Download
```bash
# everything (~83 GiB) — resumable; if it stops, re-run the same command to continue
rclone copy -P --transfers=16 r2:polymarket-dataset ./polymarket-dataset
```

To download only part of it, add filters:
```bash
# code + docs + result artifacts, without the bulk data (about 2 GB, nearly all of it the CSV bundle):
rclone copy -P r2:polymarket-dataset ./polymarket-dataset --exclude "data/**"

# skip the 47 GB v2 tape (keep registries, on-chain, Stage I, and the v1 archive):
rclone copy -P --transfers=16 r2:polymarket-dataset ./polymarket-dataset --exclude "data/parquet/tape_v2/**"

# skip the 24 GB v1 archive:
rclone copy -P --transfers=16 r2:polymarket-dataset ./polymarket-dataset --exclude "data/external/**"
```

The v1 archive is also the public dataset **Qin & Yang (2026), arXiv:2606.04217** (CC-BY-4.0); it can
be re-fetched from that source instead of downloaded here.

---

## 2. Running the analyses to reproduce the results

### Set up the code
```bash
cd polymarket-dataset

# unpack the pipeline at the root (creates src/, scripts/, notebooks/, pyproject.toml, docs/, …)
tar xzf polymarket_code.tar.gz

# create a Python 3.11+ environment and install the package
python3.11 -m venv .venv && . .venv/bin/activate
pip install -e .[notebook]
```

Use this environment's Python for everything. A too-old pyarrow (for example the one in a base
Anaconda install) fails to read these parquet files with `Repetition level histogram size mismatch`.

No path configuration is required: the code anchors data at `<repo>/data`, which is exactly where the
download placed it. (To keep the data elsewhere, set `INTELLIFI_DATA_DIR=/absolute/path/to/data`.)

### Reproduce the figures and tables
`docs/EXHIBITS.md` names, for every figure, table and quoted statistic, the script and the files behind
it. There are three levels of effort.

**With the repository alone, in seconds.** The result files under `docs/` are enough to read the two
tables and to redraw six of the ten figure panels:
```bash
python scripts/66_paper_figures.py   # writes docs/paper/figures/*.png; panels whose inputs are absent are skipped and named
```

**With the intermediate files of the share, in minutes.** `data/export/`, `data/parquet/asar/` and
`data/parquet/negrisk_v*/` hold the files that the slower steps below write. Fetch the ones a script reads,
then run it:
```bash
BASE=https://pub-2b6130581d1046399accd7722dc68ef5.r2.dev
for f in rq2_v2_wallets.parquet rq2_v2_events.parquet rq2_v2_rebates.parquet rq2_v1_wallets.parquet \
         price_series_rq1.parquet price_series_v1.parquet episode_dynamics_p1_episodes.parquet \
         episode_dynamics_p2_episodes.parquet episode_dynamics_v2_episodes.parquet; do
  curl --create-dirs -o "data/export/$f" "$BASE/data/export/$f"
done
# the per-account stores (1.8 GB in 207 files) and the fills of multi-outcome families (7 GB)
curl -O "$BASE/MANIFEST.txt"
grep -E '^data/parquet/(asar|negrisk_v[12])/' MANIFEST.txt | xargs -P 8 -I{} curl -s --create-dirs -o {} "$BASE/{}"

python scripts/66_paper_figures.py                                         # all ten panels
python scripts/67_text_statistics.py --out replication_out/text_statistics.json
diff <(python -m json.tool replication_out/text_statistics.json) <(python -m json.tool docs/text_statistics.json)
```
The `diff` should print nothing. A smaller download also works: `scripts/66_paper_figures.py` skips and names
the panels whose inputs are absent, and `scripts/67_text_statistics.py` records a block as `missing_input`
and runs the others, so the `diff` then lists those blocks and nothing else. The nine files of the `for`
loop are enough for nine of the ten panels and four of the nine blocks. The per-account stores add the
corrector-accounts panel and three blocks. The fills of multi-outcome families add the last two blocks.

**From the trade records.** The steps below rebuild every intermediate file from
`data/parquet/tape_v2/` and `data/external/polymarket_v1/`. Each step reads what earlier ones wrote. The
steps that scan a whole trade record take tens of minutes or more each on a workstation.
```bash
run() { systemd-run --user --scope -p MemoryMax=12G -p MemorySwapMax=0 python "$@"; }

# 1. profit and loss of takers, concentration, skill, fee rates
run scripts/27_platform_wide.py;  run scripts/28_v2_platform.py
run scripts/30_concentration.py;  run scripts/31_skill_signflip.py;  run scripts/53_skill_signflip_v2.py
run scripts/41_fee_rate_audit.py

# 2. multi-outcome families: fills, price gaps, the accounts that close them, time to close
run scripts/46_build_negrisk_fills.py                         # -> data/parquet/negrisk_v2/
run scripts/46_build_negrisk_fills.py --source archive        # -> data/parquet/negrisk_v1/
run scripts/47_negrisk_correction.py                          # -> data/export/rq2_v2_*
run scripts/47_negrisk_correction.py --source v1              # -> data/export/rq2_v1_*
run scripts/51_episode_dynamics.py --source v2                # -> data/export/episode_dynamics_v2*
run scripts/51_episode_dynamics.py --source v1                # -> episode_dynamics_v1*
run scripts/51_episode_dynamics.py --source v1 --period p1    # -> episode_dynamics_p1*, V1 before 1 March 2026
run scripts/51_episode_dynamics.py --source v1 --period p2    # -> episode_dynamics_p2*, V1 from 1 March 2026
run scripts/52_fee_did.py                                     # -> data/export/fee_did.json

# 3. calibration
run scripts/38_build_price_series.py --source tape            # -> data/export/price_series_rq1.parquet
run scripts/38_build_price_series.py --source archive         # -> data/export/price_series_v1.parquet
run scripts/48_fee_calibration.py                             # -> data/export/calibration_*.csv

# 4. fee by trader volume and price; rebates; the three reward rules
run scripts/49_fee_incidence.py                               # -> docs/fee_incidence_platform.json
run scripts/50_maker_rebate.py                                # -> data/export/rq2_v2_rebates.parquet
run scripts/58_asar_extract.py --memory-limit 3GB --threads 4 # -> data/parquet/asar/
run scripts/59_asar_model.py                                  # -> docs/asar_rq3.json
run scripts/60_asar_markout.py --memory-limit 3GB --threads 4
run scripts/61_asar_repaired_rule.py --memory-limit 3GB       # -> docs/asar_rq3_repaired.json
run scripts/62_rebate_tier_replay.py --memory-limit 3GB --threads 4   # -> docs/rebate_tier_replay.json
run scripts/63_corrective_trade_fees.py                       # -> docs/corrective_trade_fees.json
run scripts/64_exemption_abuse_test.py                        # -> docs/exemption_abuse_test.json
run scripts/65_taker_rebate_replay.py --memory-limit 3GB --threads 4  # -> docs/taker_rebate_replay.json

# 5. figures and the remaining quoted statistics
python scripts/66_paper_figures.py
run scripts/67_text_statistics.py
```
The scripts write their result files in place under `docs/`, so `git diff docs/` shows any difference
from the recorded results. The last step of `scripts/48_fee_calibration.py` is a check on a file of the
first stage, `data/parquet/atlas/negrisk_family_hour_sums.parquet`; it is skipped when that file is
absent, after the calibration files are written.

### Reproduce a single result
Each analysis script writes one JSON and is independently re-runnable. Full-population scans must be
run with a memory cap and on-disk spill — an uncapped DuckDB scan over the full tape can exhaust
memory — so wrap heavy jobs as shown:
```bash
mkdir -p replication_out
systemd-run --user --scope -p MemoryMax=6G \
  python scripts/33_fee_behavioral.py --out replication_out/fee_behavioral.json --memory-limit 3GB

# compare against the shipped reference
diff <(python -m json.tool replication_out/fee_behavioral.json) \
     <(python -m json.tool results_json/fee_behavioral.json)
```
On a machine without `systemd-run`, run the script directly but keep `--memory-limit` set (for
example `--memory-limit 3GB`) and prefer a machine with ≥ 16 GB of RAM for the tape-scale jobs.

### Which script reproduces which result
The figures and tables are covered above and in `docs/EXHIBITS.md`. For the other analyses, each
result is produced by exactly one script and saved as a JSON artifact — in `docs/*.json`
in the git repo, copied to `results_json/` in the data share:

| Result | Script | Output JSON |
|---|---|---|
| Regressive fee, per-order incidence | `scripts/33_fee_behavioral.py` | `fee_behavioral.json` |
| Staggered fee rollout (event-study DiD): incidence, order size, new-entrant inflow | `scripts/36_fee_rollout_did.py` | `fee_rollout_did.json` |
| Maker adverse selection & who captures the subsidy | `scripts/32_maker_economics.py` | `maker_economics.json` |
| On-chain account types (EOA / proxy / Gnosis Safe) | `scripts/37_account_types.py` | `account_types.json` |
| Behavioral actor taxonomy (market-maker / HFT / retail) | `scripts/39_actor_taxonomy.py` | `actor_taxonomy.json` |
| Platform-wide taker PnL, v1 (fee-free era) | `scripts/27_platform_wide.py` | `platform_wide.json` |
| Platform-wide taker PnL, v2 (net of fee) | `scripts/28_v2_platform.py` | `v2_platform.json` |
| Winnings concentration (Gini, top-1%) | `scripts/30_concentration.py` | `concentration.json` |
| Skill: sign-randomization + persistence | `scripts/31_skill_signflip.py` | `skill_signflip.json` |
| Skill: cross-market breadth | `scripts/38_skill_breadth.py` | `skill_breadth.json` |
| Coordination null: funding-graph entity collapse | `scripts/34_entity_funding.py` | `entity_concentration.json` |
| Coordination null: co-trading / winning graph | `scripts/35_winning_graph.py` | `winning_graph.json` |
| Supporting: position-level skilled population | `scripts/23_skilled_population.py` | `skilled_population.json` |

Run `python scripts/<name>.py --help` for each script's options (`--out`, `--memory-limit`,
`--buckets`, and window flags).

### Reproduce everything
```bash
mkdir -p replication_out
for s in 27_platform_wide 28_v2_platform 30_concentration 31_skill_signflip 32_maker_economics \
         33_fee_behavioral 34_entity_funding 35_winning_graph 36_fee_rollout_did 37_account_types \
         38_skill_breadth 39_actor_taxonomy; do
  echo "=== $s ==="
  systemd-run --user --scope -p MemoryMax=6G \
    python "scripts/${s}.py" --out "replication_out/${s#*_}.json" --memory-limit 3GB
done
```
The tape-scale jobs (27, 28, 30–39) each take on the order of tens of minutes on a workstation; the
full set is a multi-hour run.

### Notebooks
`notebooks/` (`strategy_and_efficiency.ipynb`, `vertical_slice.ipynb`, `wallet_graph.ipynb`) are
narrative and read the parquet outputs only: `jupyter lab notebooks/`. These narrate an earlier
(pre-audit) run — regenerate their figures from the current parquet before citing them. The report
and `results_json/` are the current source of truth.

---

## Conventions that matter (full detail in `DATA_DICTIONARY.md`)
- **Deduplicate the v2 tape** by `(tx_hash, evt_index)` — the resumable crawl can write a fill into
  more than one chunk file. The `v2_raw` view does this automatically; for a direct query use
  `QUALIFY row_number() OVER (PARTITION BY tx_hash, evt_index) = 1`.
- **The taker fee** lives on `is_taker_order = TRUE` rows in the v2 tape (and on the maker-fill row in
  the v1 archive); net-of-fee PnL uses the former.
- **`price` is a probability in [0, 1]** (USDC per share); `shares = usdc / price`; a winning share
  redeems for \$1.
- **Close of trading** is `closed_time` / `resolved_ts_utc`, never the scheduled `end_date` /
  `close_at`.
- **`volume` fields are share volumes, not USDC.**
- Most v1 analyses build their views over the archive with
  `intellifi.archive.register_archive_views`; the v2 tape is read through the `v2_raw` view.
