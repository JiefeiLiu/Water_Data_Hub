# Brackish Water Data Hub Project

Pipelines that attach **soil** (SSURGO) and **water-quality** (Water Quality Portal) features to each desalination facility in the public dataset, plus a **RAG prompt builder** that turns a user query into a full LLM prompt (similar plants + regulation excerpts).

## Quick Start — RAG Prompt

Give it a query about a site and it returns the full LLM prompt, with similar reference plants and relevant regulation excerpts (40 CFR Part 143) filled in.

```bash
# One-time: build the regulation index (only rerun when documents in rag_sample_extraction/RAG_database/ change)
python rag_sample_extraction/regulation_rag.py build

# Your own query -> prompt (printed; --out FILE saves it, --json adds metadata)
python rag_sample_extraction/prompt_builder.py build --query rag_sample_extraction/examples/query_example.json

# Test on a dataset plant (its real treatment is hidden and returned as ground_truth with --json)
python rag_sample_extraction/prompt_builder.py build --query-row 26 --json

# Backend: load once, then POST queries
python rag_sample_extraction/prompt_builder.py serve --port 8000
curl -X POST localhost:8000/prompt -H 'Content-Type: application/json' \
     --data @rag_sample_extraction/examples/query_example.json
```

A minimal query (copy [`examples/query_example.json`](rag_sample_extraction/examples/query_example.json) to start, or see [`examples/query_north_cape_coral.json`](rag_sample_extraction/examples/query_north_cape_coral.json) for the North Cape Coral site from the sample prompts):

```json
{
  "question": "How should we treat this water?",
  "site": {
    "purpose": "Drinking water",
    "water_source": "Groundwater",
    "plant_tds_mg_l": 3000,
    "water_quality": {"tds_mg_l": 3000, "calcium_mg_l": 120, "sodium_mg_l": 800, "ph": 7.4}
  }
}
```

Useful options:
- `--regulation-backend none` skips the regulations (no GPU needed).
- `--device cuda:1` picks the GPU.
- `--threshold 0.5` sets the reference-plant similarity cutoff.
- To change the prompt wording, edit [`rag_sample_extraction/prompt_templates/treatment_recommendation.txt`](rag_sample_extraction/prompt_templates/treatment_recommendation.txt).

The full query format and the backend API are in the [Prompt builder section](rag_sample_extraction/README.md#prompt-builder-query--full-prompt).

## Quick Start — Data Preprocessing

Rerun this whenever you add or correct facility rows. Every step reads **one input file**:

- `public_data/metadata/report207appendixA_all_tables_labeled_acc.csv` — needs `STATE`, `COUNTY`, `ACC_X` (latitude), `ACC_Y` (longitude); optionally `RAW WATER TDS OR CONDUCTIVITY` / `plant_tds_mg_l` and the `verified_*` / `Water_ACC_*` columns

Edit this CSV directly. The original Excel workbook is **not** a pipeline input (it lacks the manual coordinate/TDS fixes), and `convert_excel_tables_to_csv.py` refuses to overwrite the CSVs unless given `--force`.

Then run, from the repo root:

```bash
# 1. Water quality: download → match → merge features
python Water_quality_data/download_public_data_wqp.py --skip-recorded-searches
python Water_quality_data/match_public_data_wqp_locations.py
python Water_quality_data/add_public_data_wqp_features.py --aggregate-nearby

# 2. Soil: download → match → build the per-mukey soil table
python Soil_data/download_public_data_ssurgo.py --skip-recorded-searches
python Soil_data/match_public_data_soil_locations.py
python Soil_data/build_soil_dimension.py

# 3. Link soil to water (adds soil_match_mukey to the water-quality features)
python public_data/link_soil_key_to_wqp_features.py
```

The two download steps are incremental — they skip counties already fetched, so a rerun only pulls data for the new rows.

## Results

| File | Contents |
|------|----------|
| `public_data/processed_data/..._wqp_features.csv` | Public data + water-quality features + `soil_match_mukey` |
| `public_data/processed_data/..._soil_location_matches.csv` | Each facility → its soil map unit (`soil_match_mukey`, `soil_match_polygon_acres`) |
| `Soil_data/outputs/soil_features_dimension.csv` | Soil profile per map unit — join on `soil_match_mukey` |

(`...` is `report207appendixA_all_tables_labeled_acc`.)

## More detail

- Water quality: [`Water_quality_data/README.md`](Water_quality_data/README.md)
- Soil: [`Soil_data/README.md`](Soil_data/README.md)
- Public dataset & feature dictionary: [`public_data/README.md`](public_data/README.md)
- RAG retrieval — similar plants (hard filters + plant-TDS / water-quality similarity) and regulation passages (embedding search, offline Qwen or OpenAI API): [`rag_sample_extraction/README.md`](rag_sample_extraction/README.md)
- Prompt builder (query → full LLM prompt, CLI or HTTP backend): [`rag_sample_extraction/README.md#prompt-builder`](rag_sample_extraction/README.md#prompt-builder-query--full-prompt)
