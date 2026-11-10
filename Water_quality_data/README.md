# Water Quality Data (WQP) Processing

This directory downloads Water Quality Portal (WQP) sample results for the state/county locations in the public dataset, matches each public row to nearby WQP monitoring stations, and merges aggregated water-quality features back into the public dataset.

**End product:** the public dataset with water-quality feature columns appended (plus a `soil_match_mukey` column linking to the soil pipeline).

```text
public_data/processed_data/report207appendixA_all_tables_labeled_acc_wqp_features.csv
```

---

## Folder Layout

- `metadata/` — manifests and registries: `public_data_wqp_manifest.csv`, `public_data_wqp_unmatched.csv`, `public_data_wqp_downloaded_counties.json`, and the `targeted_missing_wqp_*` recovery files.
- `outputs/` — derived reports: count summary, feature manifest, missingness report.
- `wqp_result_zips/`, `wqp_station_zips/` — raw downloads.
- Source public dataset lives in `public_data/metadata/`; matched outputs land in `public_data/processed_data/`.

## Pipeline Overview

The process is four steps. Each step reads the previous step's output, so they must run in order.

| # | Step | Script | Reads | Writes |
|---|------|--------|-------|--------|
| 1 | **Download** WQP results by state/county | `download_public_data_wqp.py` | `public_data/metadata/report207appendixA_all_tables_labeled_acc.csv` | `wqp_result_zips/`, `metadata/public_data_wqp_manifest.csv` |
| 2 | **Match** public coordinates to WQP stations | `match_public_data_wqp_locations.py` | `metadata/..._labeled_acc.csv` + `wqp_result_zips/` | `processed_data/..._wqp_location_matches.csv` |
| 3 | **Merge** aggregated features into the dataset | `add_public_data_wqp_features.py` | `processed_data/..._wqp_location_matches.csv` | `processed_data/..._wqp_features.csv` |
| 4 | **Check** missing values | `print_public_data_missingness.py` | `processed_data/..._wqp_features.csv` | `outputs/public_data_wqp_feature_missingness.csv` |

Paths are relative to the repo root; `...` is `report207appendixA_all_tables_labeled_acc`. Source CSVs live in `public_data/metadata/`, matched outputs in `public_data/processed_data/`.

### Reproduce everything

Run from the repo root. Step 1 is slow (network) and is safe to skip if `wqp_result_zips/` is already populated.

```bash
# 1. Download WQP result zips (skips counties already downloaded)
python Water_quality_data/download_public_data_wqp.py --skip-recorded-searches

# 2. Match each public row to nearby WQP stations
python Water_quality_data/match_public_data_wqp_locations.py

# 3. Merge water-quality features into the public dataset
python Water_quality_data/add_public_data_wqp_features.py --aggregate-nearby

# 4. Report missing values
python Water_quality_data/print_public_data_missingness.py \
  --output Water_quality_data/outputs/public_data_wqp_feature_missingness.csv
```

---

## Step 1 — Download

Reads `STATE` and `COUNTY` from `public_data/metadata/report207appendixA_all_tables_labeled_acc.csv`. For each unique state/county it queries the WQP Result service twice, once per characteristic group, and saves a zipped CSV per query into `wqp_result_zips/<state FIPS>/`.

Query settings:

- **Location:** WQP `countycode` (or `statecode` when the row has no county)
- **Sample media:** `water`, `Water`
- **Characteristic groups:** one query for `Inorganics, Major, Metals`, one for `Physical`
- **Providers:** `NWIS`, `STEWARDS`, `STORET`
- **Format:** zipped CSV, `sorted=no` (faster for large downloads)

Desalination-focused characteristic names are requested per group:

- `Inorganics, Major, Metals`: alkalinity, bicarbonate, carbonate, hardness, calcium, magnesium, sodium, potassium, chloride, sulfate, fluoride, boron, silica, iron, manganese, nitrate, nitrite, sodium adsorption ratio, sodium plus potassium
- `Physical`: pH, conductivity, specific conductance, salinity, total dissolved solids, temperature, water temperature, turbidity

```bash
# Full download, skipping counties already in the registry
python Water_quality_data/download_public_data_wqp.py --skip-recorded-searches

# Build the manifest only, without downloading zips (fast dry run)
python Water_quality_data/download_public_data_wqp.py --manifest-only --skip-counts

# Rebuild the completed-search registry from the manifest, without contacting WQP
python Water_quality_data/download_public_data_wqp.py --registry-from-manifest

# Sanity check the manifest / count summary
python Water_quality_data/test_load_public_data_wqp.py
```

`public_data_wqp_downloaded_counties.json` records completed searches so `--skip-recorded-searches` can resume without re-downloading.

---

## Step 2 — Match Locations

Matches each public row to WQP monitoring stations within a **10 km** radius (`--max-nearest-km`). The match point is chosen per row:

- **Verified source-water coordinates** (`Water_ACC_X`, `Water_ACC_Y` with `verified_water_acc = Yes`) when present — water quality describes the water the plant draws, so its source location is the better match point.
- Otherwise the **plant coordinates** (`ACC_X` = latitude, `ACC_Y` = longitude). Unverified (estimated) source-water coordinates are not used.

`wqp_match_coordinate_source` records which was used (`source_water` / `plant`). `--plant-coordinates-only` reverts to always using the plant location. Candidate stations still come from the result zips of the plant's state/county, so a source-water point far outside that county would only find stations near the county edge.

**Analyte-prioritized matching (default).** For each point the matcher prefers the nearest station that actually carries major-ion chemistry (the `Inorganics, Major, Metals` group: calcium, magnesium, sodium, potassium, ...) over a *closer* physical-only station that only reports pH, conductance, or temperature. If no chemistry station is in range it falls back to the nearest station of any kind, so physical coverage is never lost. Without this, points matched whichever station was physically closest — often a continuous-monitoring site with no lab chemistry — which was the single biggest cause of missing calcium/magnesium/sodium/TDS.

The matcher also records **every** station within the radius (`wqp_nearby_station_ids`, `wqp_nearby_result_zips`), which Step 3 uses for neighborhood aggregation.

```bash
python Water_quality_data/match_public_data_wqp_locations.py

# Fast rerun: reuse station metadata already on disk, skip per-station counting
python Water_quality_data/match_public_data_wqp_locations.py --skip-station-download --skip-result-counts

# Revert to plain nearest-station matching, or change the priority group
python Water_quality_data/match_public_data_wqp_locations.py --no-analyte-priority
python Water_quality_data/match_public_data_wqp_locations.py --priority-characteristic-types "Inorganics, Major, Metals"
```

`wqp_match_method` records which rule produced each match: `nearest_priority_station` (chemistry station) or `nearest_station` (physical-only fallback).

---

## Step 3 — Merge Features

Aggregates WQP results into **one column set per analyte** and appends them to the public dataset.

**Two design decisions make the columns dense rather than sparse:**

1. **Merge fractions + convert units.** All sample fractions (`Dissolved`, `Total`, `Total Recoverable`, ...) for an analyte are merged, and every numeric value is converted to a single target unit before aggregation. Without this, one analyte fragmented across many `(characteristic, fraction, unit)` variants that were each ~99% empty.

   | Analyte group | Target unit | Conversions applied |
   |---|---|---|
   | calcium, magnesium, sodium, potassium, ... | `mg/L` | `ueq/L`/`meq/L` via per-ion equivalent weights; `ug/L` scaled |
   | conductivity, specific conductance | `uS/cm` | `mS/cm` scaled; `umho/cm`/`umho` treated as `uS/cm` |
   | salinity | `ppth` | `PSU`/`ppt` treated as equivalent |
   | temperature | `deg C` | `deg F` converted; `Temperature` and `Temperature, water` merged |
   | turbidity | `NTU` | `FNU`/`NTRU`/`JTU` treated as `NTU` |
   | pH, sodium adsorption ratio | unitless | none |

   Values in a unit that **cannot** be converted (e.g. TDS reported as `tons/day`, a load rather than a concentration) are excluded from the numeric summaries and counted in `unconvertible_count`, so incompatible units are never silently mixed.

2. **`--aggregate-nearby` (recommended).** Pools results from *every* station within the match radius instead of only the single matched station. Chemistry lives at major-ion stations and physical parameters often live at separate nearby monitoring sites, so pooling populates both for the same point.

3. **`--recent-years N` recency window (default 30).** Only results from the last N years (by `ActivityStartDate`) are aggregated, so features reflect *recent* water quality rather than the full multi-decade record (WQP data reaches back to the early 1900s). Undated results are kept. Use `--recent-years 0` for all history. With the default 30-year window, analytes whose data predates the window drop out entirely (e.g. `sodium plus potassium`, last sampled 1980).

```bash
# Recommended: pool all stations within the radius, last 30 years
python Water_quality_data/add_public_data_wqp_features.py --aggregate-nearby

# A different window, or the full multi-decade record
python Water_quality_data/add_public_data_wqp_features.py --aggregate-nearby --recent-years 15
python Water_quality_data/add_public_data_wqp_features.py --aggregate-nearby --recent-years 0

# Single matched station only (default station selection)
python Water_quality_data/add_public_data_wqp_features.py

# Legacy layout: one column set per (characteristic, fraction, unit), no unit conversion
python Water_quality_data/add_public_data_wqp_features.py --per-triple
```

Columns generated per analyte:

`result_count`, `activity_count`, `numeric_count`, `nondetect_count`, `unconvertible_count`, `mean`, `min`, `median`, `max`, `latest_value`, `latest_date`, `first_date`, `last_date`

**Dates are retained per analyte** (`first_date` / `last_date` / `latest_date`) plus per row (`wqp_feature_first_sample_date` / `wqp_feature_last_sample_date`). With the default 30-year window these dates fall inside the window; a `mean`/`min`/`max` still summarizes the whole neighborhood over that span, so use the date columns to judge temporal validity or narrow the window further.

`outputs/public_data_wqp_feature_manifest.csv` maps each feature stem back to its target unit, source characteristic names, merged fractions, and source units.

---

## Step 4 — Missingness Report

```bash
python Water_quality_data/print_public_data_missingness.py \
  --output Water_quality_data/outputs/public_data_wqp_feature_missingness.csv
```

Writes one row per column: `column`, `missing_count`, `total_count`, `missing_percent`.

---

## Current Results

Produced by the reproduce block above (`--aggregate-nearby`, default 30-year window):

- Input rows: **86**
- Matched rows within 10 km: **83** (80 to a major-ion-chemistry station, 3 physical-only fallback)
- Match point: verified source-water coordinates for **9** plants, plant coordinates for **77**
- Analyte groups: **13**; WQP feature columns added: **175** (`iron` and `manganese` now appear via the Texas statewide data; `sodium plus potassium` has no data in the last 30 years). The per-plant stats CSV keeps its fixed 11-analyte set.
- Unmatched: 3 rows whose nearest station is more than 10 km away (every row has coordinates and candidate data)

Missing-value rates after processing. The ~3.5% floor is the 3 unmatched rows; the rest is matched neighborhoods with no result for that analyte within the 30-year window:

| Analyte | Kind | Missing% |
|---|---|---|
| pH | physical | 5.8% |
| specific conductance | physical | 8.1% |
| total dissolved solids | chemical | 9.3% |
| temperature | physical | 9.3% |
| calcium | chemical | 13.9% |
| magnesium | chemical | 13.9% |
| sodium | chemical | 13.9% |
| turbidity | physical | 15.1% |
| conductivity | physical | 40.7% |
| salinity | physical | 51.2% |

These figures follow the manual coordinate corrections in the input CSV (8 missing coordinates filled, 18 corrected) and the October 2026 completion of three downloads that had failed in June: Texas statewide (both characteristic groups) and Orange County, CA physical.

---|---|---|
| pH | physical | 13.9% |
| total dissolved solids | chemical | 16.3% |
| specific conductance | physical | 16.3% |
| temperature | physical | 17.4% |
| calcium | chemical | 17.4% |
| magnesium | chemical | 17.4% |
| sodium | chemical | 17.4% |
| turbidity | physical | 22.1% |
| conductivity | physical | 46.5% |
| salinity | physical | 55.8% |

These figures follow the manual coordinate corrections in the input CSV, which filled the 8 previously missing coordinates and moved 18 others. Conductivity and salinity remain high because few stations measure them at all — a data-availability limit, not a pipeline gap.

---

## Adding New Data To The Public Dataset

When new facility rows are added to the public dataset, re-run the pipeline to attach water-quality features to them. The download step is incremental, so only new counties are fetched.

1. **Update the input CSV** `public_data/metadata/report207appendixA_all_tables_labeled_acc.csv` — every step reads it. New rows need `STATE`, `COUNTY`, and **coordinates** (`ACC_X` latitude, `ACC_Y` longitude); rows without coordinates can never be matched. Do not regenerate it from the Excel workbook, which lacks the manual fixes.

2. **Download only the new counties.** The registry makes this incremental:

   ```bash
   python Water_quality_data/download_public_data_wqp.py --skip-recorded-searches
   ```

3. **Re-run matching and merging** (these always reprocess all rows, which is cheap):

   ```bash
   python Water_quality_data/match_public_data_wqp_locations.py
   python Water_quality_data/add_public_data_wqp_features.py --aggregate-nearby
   python Water_quality_data/print_public_data_missingness.py \
     --output Water_quality_data/outputs/public_data_wqp_feature_missingness.csv
   ```

### Things to watch for with new rows

- **`COUNTY=none` rows.** The downloader falls back to a statewide query and the matcher falls back to statewide result zips, so these still work — but statewide zips are large. If a row's county can be inferred from its coordinates, adding it to `metadata/targeted_missing_wqp_counties.csv` and downloading that county gives a tighter, faster match.
- **County name mismatches.** WQP county names must match after normalization. Known fixes live in `COUNTY_KEY_ALIASES` (e.g. `CA,SANTA MONICA` → Los Angeles County; `TX,Hildalgo` → Hidalgo County) and `INFERRED_COUNTY_KEY_BY_SOURCE_ROW` in `match_public_data_wqp_locations.py`. Check `metadata/public_data_wqp_unmatched.csv` after Step 1 — anything listed there needs an alias or a targeted download.
- **New analytes.** If you widen `--characteristic-names`, add the new characteristic to `ANALYTE_REGISTRY` (and, for ionic units, `EQUIVALENT_WEIGHT`) in `add_public_data_wqp_features.py`. Unregistered characteristics still export, but keep their unit in the column name instead of being merged into one analyte.
- **The feature column set can change.** Columns are derived from the analytes actually found at matched stations, so adding rows in a new region may add or drop columns. Re-run Step 4 and diff the missingness report to see what changed.

---

## Files And Directories

**Scripts (in pipeline order)**

- `download_public_data_wqp.py` — Step 1: batch downloader for WQP county/state result data
- `match_public_data_wqp_locations.py` — Step 2: analyte-prioritized station matcher
- `add_public_data_wqp_features.py` — Step 3: analyte aggregation, unit conversion, feature merge
- `print_public_data_missingness.py` — Step 4: per-column missing-value report
- `test_load_public_data_wqp.py` — manifest / count-summary sanity check

**Raw data**

- `wqp_result_zips/` — raw zipped WQP result CSVs, grouped by state FIPS code
- `wqp_station_zips/` — WQP monitoring-location metadata zips used for coordinate matching

**Manifests and registries** (in `metadata/`)

- `metadata/public_data_wqp_manifest.csv` — one row per matched state/county search: query URL, output path, status, WQP count headers
- `metadata/public_data_wqp_unmatched.csv` — searches that could not be matched to a WQP county code
- `metadata/public_data_wqp_downloaded_counties.json` — registry of completed searches, used by `--skip-recorded-searches`
- `metadata/targeted_missing_wqp_counties.csv` — coordinate-inferred county list used to recover `COUNTY=none` rows
- `metadata/targeted_missing_wqp_manifest.csv` — manifest for those targeted recovery downloads

**Outputs**

- `outputs/public_data_wqp_count_summary.csv` — site/activity/result counts per WQP query, from response headers
- `outputs/public_data_wqp_feature_manifest.csv` — maps each feature stem to its target unit, source characteristics, merged fractions, source units
- `outputs/public_data_wqp_feature_missingness.csv` — per-column missing-value report

---

## Data Source

Water Quality Portal Result service:

- https://www.waterqualitydata.us/#advanced=true
- https://www.waterqualitydata.us/webservices_documentation/
