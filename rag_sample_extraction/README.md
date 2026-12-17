# RAG Sample Extraction

This folder builds the retrieved context for the LLM prompt. It has two retrievers:

- **Similar plants** (`extract_rag_samples.py`, sections 1–3 below) — reference plants from
  the public dataset, used as few-shot examples.
- **Regulations** (`regulation_rag.py`, see [Regulation retrieval](#regulation-retrieval)) —
  passages from regulation documents such as 40 CFR Part 143, found by embedding search.

**`prompt_builder.py`** puts both together: give it a query (one site plus an optional question)
and it returns the full LLM prompt. It works from the command line or as an HTTP backend; see
[Prompt builder](#prompt-builder-query--full-prompt).

## Similar-plant retrieval

Selects the most similar existing plants from the public dataset to use as **positive
few-shot examples** for a query plant's prompt. Every plant in the dataset is an operating
facility, so a retrieved neighbor is an implicit positive ("this water was worth processing").

There are **two similarity scores**, and each one picks its own reference plants:

| Score | Features | Reference plants are used for |
|---|---|---|
| **Treatment similarity** (sections 2a–2d) | Plant-reported TDS (weight 0.6) + 8 salinity/ion analytes: TDS, specific conductance, salinity, conductivity, Ca, Mg, Na, K (weight 0.4) | Main process, recovery, concentrate handling (`[R#]` in the prompt) |
| **Pre-treatment similarity** (section 2e) | pH, temperature, turbidity | Pre-treatment: acid/antiscalant, filtration (`[P#]` in the prompt) |

pH, temperature and turbidity drive scaling, fouling and filtration rather than salinity, so
they can point to different plants than salinity does. Keeping them separate stops them from
diluting the salinity match, and lets the model learn pre-treatment from plants with similar
feed conditions.

Selection has two stages: **hard filters first, then similarity.** The similarity itself
combines two parts — one from the TDS each plant reports, one from the nearby water-quality
data — with the plant TDS weighted higher.

## 1. Hard filters (must all pass)

A candidate is only comparable if it shares the query's:

| Filter | Column | Why |
|--------|--------|-----|
| `purpose` | `PURPOSE` | Different intended uses (drinking water vs. reuse) are regulated differently. |
| `source` | `WATER SOURCE` | Source type drives salinity / sodium / ion makeup. |
| `process` | `TYPE` | Process family behaves differently (RO ≠ NF ≠ …). |

Each value is normalized into a **set of tokens**, and a candidate passes a filter if it shares
**any** token with the query:

- **purpose** — the whole value (exact match after lowercasing).
- **source** — split on `and`, `/`, `,`, `;`, `&`, `+`, with qualifiers like `(lake)` dropped,
  so `"Surface water and groundwater"` → `{surface water, groundwater}` and matches a
  `groundwater` query. Every wastewater-type source (`secondary effluent`, `sewage`, `sewer`,
  `reclaimed water`, `wastewater treatment plant`, …) becomes the single token `wastewater`.
- **process** — every family named in the type: `ro`, `nf`, `ed`, `membrane_filtration`
  (else `other`). `"Microfiltration / reverse osmosis"` → `{membrane_filtration, ro}`, so it
  matches an RO query.

If the query's own value for a filter is unknown, that filter is skipped. Disable filters with
`--filters purpose,source` or `--filters none`.

## 2. Similarity (on the survivors)

Two similarities are computed for each query–candidate pair and then combined.

### 2a. Plant-TDS similarity (`sim_plant_tds`)

Compares the raw-water TDS each plant itself reports (`plant_tds_mg_l`). It is a direct
measurement of the plant's actual feed water, which is why it gets the larger weight.

1. **Log-scale** it: `log(1 + TDS)`, so "300 vs 3,000" counts like "3,000 vs 30,000".
2. **Z-score** it across all plants that report TDS: `z = (value − average) / spread`.
3. `sim_plant_tds = 1 / (1 + |z_query − z_candidate|)` — 1 = identical, falls toward 0 as they differ.

### 2b. Water-quality similarity (`sim_water_quality`)

Compares the 30-year water-quality **analyte medians** from nearby monitoring stations, using the
**8 salinity/ion analytes**: TDS, specific conductance, salinity, conductivity, Ca, Mg, Na and K.
pH, temperature and turbidity are left out here and get their own score (2e). The TDS feature is
the water-quality median only, so TDS is not counted twice.

**Step A — put analytes on a comparable scale (standardize).**
Raw analytes are not comparable: TDS is in the hundreds–thousands while pH is ~7, so without
scaling TDS would dominate. Two fixes:

1. **Log-scale** the analytes that span orders of magnitude (TDS, conductance, salinity, the
   ions, and turbidity in 2e), so differences are read as *ratios*. pH (already logarithmic)
   and temperature stay as-is.
2. **Z-score** each analyte across all plants: `z = (value − average) / spread`. After this,
   every analyte is centered at 0 with a spread of 1, so a "1-unit" difference means the same
   thing for TDS as for pH.

**Step B — measure the gap (distance).**
For two plants, take the difference of their z-scores on each analyte, square it, and average
(weighted) across the analytes they *both* have:

```
distance = sqrt(  sum over shared analytes of  weight × (z_query − z_candidate)²
                  ──────────────────────────────────────────────────────────── )
                              sum of those weights
```

Only analytes present in **both** plants are used, and the sum is divided by the weights
actually used (a *Gower-style* average), so a plant missing a few analytes still gets a fair,
comparable score. `distance = 0` means identical.

**Step C — turn distance into a score.**
`sim_water_quality = 1 / (1 + distance)` — between 0 and 1, where 1 = identical.

**Analyte weights** scale how much each analyte counts in Step B. They are **equal (all 1) for
now**. When the expert provides a sorted feature-importance list, convert it to per-analyte
weights and pass `--weights weights.json` (or a two-column `analyte,weight` CSV).

### 2c. Combine the two

```
similarity = w · sim_plant_tds + (1 − w) · sim_water_quality
```

`w` is `--plant-tds-weight` (default **0.6**), so plant TDS outweighs the water-quality profile.
`0` ignores plant TDS; `1` uses plant TDS only.

**Missing values.** Plant TDS is unreported for some plants (71 of 86 report one), and some
plants have no nearby water-quality data. A part that cannot be computed is **dropped and the
weights are renormalized**:

| Plant TDS on both? | Water quality on both? | similarity |
|---|---|---|
| yes | yes | `0.6 · sim_plant_tds + 0.4 · sim_water_quality` |
| no (either plant missing) | yes | `sim_water_quality` |
| yes | no | `sim_plant_tds` |
| no | no | pair skipped |

Missing data is treated as *no evidence*, not as *different*, so a plant is neither rewarded
nor penalized for an unreported value. The output's `sim_plant_tds` / `sim_water_quality`
columns show which parts were used (blank = not available).

### 2d. Wastewater exception

Wastewater is not natural water, so the nearby water-quality data does not describe it. A
wastewater query is compared on **plant TDS only**; if it reports no plant TDS, there are no
comparable samples and nothing is returned.

### 2e. Pre-treatment similarity (separate score)

Uses only **pH, temperature and turbidity** (30-year near-site medians). Steps A–C are the same
as in 2b (log-scale turbidity, z-score, Gower distance, `1 / (1 + distance)`), and plant TDS
is not used. Rules:

- **Same hard filters** as treatment (purpose, source, process): groundwater and surface water
  need very different pre-treatment.
- **At least 2 of the 3 features** must be shared with the query (`--pretreatment-min-features`,
  default 2). A match on one feature alone is too thin.
- **Wastewater queries** get no pre-treatment references, for the same reason as 2d.

Scores run higher than the treatment score because there are only 3 features. Across all
queries the best pre-treatment match is typically 0.6–0.9, and about half of all candidates
score below 0.5. The prompt builder therefore uses a separate threshold,
`pretreatment_threshold` (default 0.5).

### Worked example — query row 26 (North Cape Coral) vs. row 17 (Labelle WTP No. 2)

| Part | Query | Candidate | Result |
|---|---|---|---|
| Plant TDS | 2,700 mg/L → z = 1.050 | 2,464 mg/L → z = 0.954 | `sim_plant_tds = 1 / (1 + 0.096) = 0.912` |
| Water quality | 7 shared salinity/ion analytes | | `sim_water_quality = 0.690` |
| Combined | | | `0.6 × 0.912 + 0.4 × 0.690 = 0.823` |

## 3. Selection

The **top-k** survivors by combined similarity are the selected positive samples. Optionally,
`--bottom-k` also returns the **least similar** survivors — same-class plants (they pass the
same hard filters) whose water is most different from the query. These are useful as
contrast/negative examples to offset the all-positive-label bias. The two selections never
overlap; the bottom is ranked most-dissimilar first.

`--pretreatment-k` adds the **top-x pre-treatment** matches (section 2e) as a separate selection.
It may share plants with the treatment top-k.

## Usage

```bash
# One query plant (leave-one-out), top 5 similar samples
python rag_sample_extraction/extract_rag_samples.py --query-row 26 --top-k 5

# Also return the 3 most dissimilar same-class plants as contrast
python rag_sample_extraction/extract_rag_samples.py --query-row 26 --top-k 5 --bottom-k 3

# Also return the 3 most similar plants on pH / temperature / turbidity (pre-treatment references)
python rag_sample_extraction/extract_rag_samples.py --query-row 26 --top-k 5 --pretreatment-k 3

# Every plant as a query -> combined table
python rag_sample_extraction/extract_rag_samples.py --all-queries --top-k 5 --bottom-k 3 --pretreatment-k 3

# Change how much plant TDS counts against the water-quality profile (default 0.6)
python rag_sample_extraction/extract_rag_samples.py --query-row 26 --plant-tds-weight 0.75

# Later: expert-weighted analytes
python rag_sample_extraction/extract_rag_samples.py --query-row 26 --weights weights.json

# Options: --filters purpose,source,process | none    (default all three)
#          --exclude-same-county   (drop query's own state+county; avoids shared-neighborhood leakage)
```

## Input and output

**Input:** `Water_quality_data/outputs/water_quality_stats_30yr_per_plant.csv` (one row per
plant, built by `Water_quality_data/build_water_quality_stats_dataset.py`). It uses `PURPOSE`,
`WATER SOURCE`, `TYPE` for the filters, `plant_tds_mg_l` for the plant-TDS part, and the
`*_median` analyte columns for the water-quality part.

**Output:** `outputs/rag_topk_query_<id>.csv` (single query) or
`outputs/rag_topk_all_queries.csv` (every plant as a query). One row per selected sample:
`query_row`, `selection` (`top` = similar, `bottom` = dissimilar, `pretreatment` = similar on
pH/temperature/turbidity), `rank`, `similarity` (the treatment score for top/bottom, the
pre-treatment score for pretreatment rows), `sim_plant_tds`, `sim_water_quality` (both blank on
pretreatment rows), `features_used` (shared analytes for that score), the candidate's facility fields, its `plant_tds_mg_l`, and its analyte medians.

## Current results

- **Row 26 (North Cape Coral RO):**
  - Treatment: Labelle WTP No. 2 (0.82), City of Hialeah RO (0.81) and Green Meadows WTP (0.74),
    all Florida brackish-groundwater RO plants with plant TDS of 1,900–3,400 mg/L, close to
    North Cape Coral's 2,700.
  - Pre-treatment: Hood Road Membrane WP (0.96), Oldsmar WRF (0.90) and City of Lake Worth RO
    (0.82).
- **All plants as queries (top 5 + bottom 3):** 78 of 86 get matches (596 selected samples).
  Of those samples, 340 used both parts, 190 water quality only (plant TDS missing), and 66
  plant TDS only (no water-quality data, including wastewater).
- **Pre-treatment (top 3):** 70 of 86 queries get matches (210 rows, 175 on all 3 features and
  35 on 2).
- **No matches for 8 queries:** plants with no same-class candidate (e.g. the only seawater
  plant), wastewater plants with no plant TDS, or plants with neither plant TDS nor
  water-quality data.

## Planned extensions (not yet implemented)

- Expert-weighted analytes (drop in `--weights`).
- A minimum-evidence guard (e.g. require ≥ N shared analytes) so a match resting on very little
  data cannot rank too high.
- Diversity among the k samples (MMR) instead of pure top-k.
- Optionally add soil features to the similarity.

## Regulation retrieval

`regulation_rag.py` is a classical RAG retriever over the regulation documents in
`RAG_database/` (currently *40 CFR Part 143 — National Secondary Drinking Water Regulations*).
Documents are embedded **once** and saved; each query is embedded with the **same model** and
compared against them.

### How it works

1. **Extract** — `pdftotext -layout` keeps table rows intact (e.g. `Total dissolved solids (TDS)
   500 mg/l.`). Running page headers and footers (`page 2 of 16`, `40 CFR 143.4(b) (enhanced
   display)`) are removed. `.txt` and `.md` files are read directly.
2. **Chunk by paragraph** (default) — CFR documents are first split at their `§` headers, then
   each paragraph of a section becomes one chunk, carrying its section number, title and pages.
   Each chunk starts with a label such as `40 CFR Part 143 — § 143.3 Secondary maximum
   contaminant levels. (paragraph 1 of 2)` so the embedding knows where the text comes from.
   A few rules keep paragraphs meaningful:
   - a paragraph cut by a **page break** is rejoined (it continues mid-sentence, or a table
     repeats its header row on the next page — so the whole limits table stays one chunk);
   - a **lead-in** ending in `:` ("…are as follows:") is attached to the paragraph it introduces;
   - a bare **source citation** (`[44 FR 42198, July 19, 1979, …]`) is attached to the paragraph before;
   - **fragments** under 8 words are attached to the next paragraph; paragraphs over 500 words are
     split with a 60-word overlap;
   - the **title page / table of contents** is left out (it matches keywords but holds no rule text).

   `--chunking section` instead packs each section into ~350-word parts. Documents without `§`
   headers are treated as one section.
3. **Embed and save** — every chunk is embedded and stored under
   `regulation_index/<backend>__<model>/` (`chunks.jsonl`, `embeddings.npy`, `meta.json`).
4. **Search** — the query is embedded, compared by cosine similarity with every chunk, and the
   top-k chunks are returned with their section, pages and score. The printed preview shows the
   chunk lines that share the most words with the query (also returned as `highlight` in
   `--json`), so the answer is visible — e.g. `Total dissolved solids (TDS) 500 mg/l.`. The preview
   is display only; ranking comes from the embeddings.

### Embedding backends

| `--backend` | Model (default) | Runs | Needs |
|---|---|---|---|
| `qwen` (default) | `Qwen/Qwen3-Embedding-4B` | offline on a local GPU (picks the GPU with the most free memory; `--device` to override) | the model in the HF cache (downloaded automatically on first use, ~8 GB) |
| `openai` | `text-embedding-3-small` | OpenAI embeddings API | `OPENAI_API_KEY` (optional `OPENAI_BASE_URL`) |

Vectors from different models cannot be compared, so **each backend/model has its own index**,
and a search always embeds the query with the model that built the index. Qwen queries are
prefixed with a task instruction (`--instruction` to change it); documents are not.

### Usage

```bash
# Build (or update) the index — re-runs embed only new or changed chunks
python rag_sample_extraction/regulation_rag.py build                    # offline Qwen
python rag_sample_extraction/regulation_rag.py build --backend openai   # API
python rag_sample_extraction/regulation_rag.py build --chunking section # ~350-word parts instead of paragraphs

# Search
python rag_sample_extraction/regulation_rag.py search "What is the maximum TDS allowed in drinking water?"
python rag_sample_extraction/regulation_rag.py search --top-k 3 --json "secondary standard for sulfate"
python rag_sample_extraction/regulation_rag.py search --backend openai "Are lead pipes allowed?"
```

To add documents, drop the `.pdf`/`.txt`/`.md` files into `RAG_database/` and run `build`
again. In code, load the index once and query it many times:

```python
from regulation_rag import RegulationRetriever
retriever = RegulationRetriever(backend="qwen")          # loads index + model once
hits = retriever.search("acceptable pH range after RO", top_k=3)
# each hit: section_id, section_title, pages, score, text, source_file, ...
```

### When to rebuild

The saved document embeddings stay valid until the **documents**, the **model**, or the
**chunking settings** (`CHUNK_CONFIG` in the script) change. `build` handles all three: it
re-embeds only chunks whose text changed, and a chunking change re-embeds everything. Changing
`--chunking` rebuilds the same index directory, so search always uses whichever chunking was built last.

### Current index

40 CFR Part 143 (16 pages) → 140 paragraph chunks (median 31 words), 2,560-dimensional
Qwen3-Embedding-4B vectors. Test questions (top result and preview):

| Query | Top result | Preview |
|---|---|---|
| What is the maximum total dissolved solids allowed in drinking water? | § 143.3 Secondary maximum contaminant levels | `Total dissolved solids (TDS) 500 mg/l.` |
| What pH range is acceptable for treated drinking water after reverse osmosis? | § 143.3 | `pH 6.5-8.5.` |
| What is the chloride limit? | § 143.3 | `Chloride 250 mg/l.` |
| How often must a water system monitor secondary contaminants? | § 143.4(a) Monitoring | "…monitored at intervals no less frequent than…" |
| Can a state set a higher TDS limit than the federal level? | § 143.3 | "The States may establish higher or lower levels…" |
| Are lead pipes allowed in new plumbing for a water treatment plant? | § 143.13 Use prohibitions | "(a) No person may use any pipe… that is not lead free…" |

With the earlier ~350-word section chunks, the monitoring question ranked § 143.4 second; one
chunk per paragraph puts the matching rule first and makes the preview show the answer line.

## Prompt builder (query → full prompt)

`prompt_builder.py` takes a user query and returns the finished prompt. It retrieves similar
plants, retrieves regulation excerpts, and fills both into
[`prompt_templates/treatment_recommendation.txt`](prompt_templates/treatment_recommendation.txt).
The template is plain text, so you can edit the instructions without touching code.

### Query format

Only `site` is required. For similarity, the site needs a plant TDS, water-quality values, or both.
Every other field is optional and simply appears in the prompt when it is given.
See [`examples/query_example.json`](examples/query_example.json), or
[`examples/query_north_cape_coral.json`](examples/query_north_cape_coral.json) for the North Cape
Coral site from the sample prompts, written as a user query.

```json
{
  "question": "How should we treat this water, and will it meet the secondary standards?",
  "site": {
    "name": "...", "city": "...", "state": "FL", "county": "Lee", "latitude": 26.64, "longitude": -81.87,
    "purpose": "Drinking water", "water_source": "Groundwater",
    "process": null,
    "capacity_mgd": 5, "concentrate_disposal": "Deep well injection",
    "plant_tds_mg_l": 3000,
    "water_quality": {"tds_mg_l": 3000, "calcium_mg_l": 120,
                      "magnesium_mg_l": {"median": 95, "min": 70, "max": 130}}
  },
  "options": {"top_k_plants": 3, "top_k_pretreatment": 2, "top_k_regulations": 3,
              "similarity_threshold": 0.5, "pretreatment_threshold": 0.5,
              "weak_references": "omit", "plant_tds_weight": 0.6, "exclude_rows": []}
}
```

- **`purpose`, `water_source`, `process`** are the hard filters (section 1). Leave `process` null
  unless a process has already been chosen.
- **`water_quality` keys** are `tds_mg_l`, `spec_conductance_us_cm`, `salinity_ppth`,
  `conductivity_us_cm`, `calcium_mg_l`, `magnesium_mg_l`, `sodium_mg_l`, `potassium_mg_l`, `ph`,
  `temperature_deg_c` and `turbidity_ntu`. Each value is either a number or `{median, min, max}`.
  Unknown keys are rejected so that a typo is never silently ignored.
- **`exclude_rows`** lists dataset rows that are never used as references. Use it when the
  query site is already in the dataset (the North Cape Coral example sets `["26"]`), or it would
  retrieve itself.
- **`weak_references`** controls what happens when no plant reaches the threshold:
  - `"omit"` (default) drops the references and tells the LLM to reason from first principles.
  - `"show"` keeps them but labels them LOW SIMILARITY.
- **Testing on a dataset plant:** send `{"query_row": "26"}` (add `"with_process": true` to reveal
  the process). This builds a blind query from that plant:
  - its treatment is withheld from the prompt;
  - the plant is excluded from its own references;
  - its real treatment train is returned as `ground_truth`, which never goes into the prompt.

### What gets added

| Prompt section | Source |
|---|---|
| TREATMENT REFERENCE PLANTS `[R#]` | `top_k_plants` plants by treatment similarity (TDS + ions) at or above `similarity_threshold`. Each shows its source-water statistics and *how it is treated*: process, recovery, pressure, pre-treatment, blending, permeate TDS, post-treatment and concentrate. |
| PRE-TREATMENT REFERENCE PLANTS `[P#]` | `top_k_pretreatment` plants by pre-treatment similarity (pH, temperature, turbidity) at or above `pretreatment_threshold`. Each shows those three values and its process, recovery, feed pressure and pre-treatment. A plant that is also an `[R#]` is marked as the same plant. |

Defaults: k = `top_k_plants` = **3** treatment references and x = `top_k_pretreatment` = **2**
pre-treatment references. A facility listed as several dataset rows (Hood Road Membrane WP has an
NF and an RO train) fills **one** slot and is shown with all its trains. A `query_row` test on one
of its trains also excludes the other train.
| REGULATION EXCERPTS `[G#]` | Top-k regulation chunks from two searches. The first is a default search that names the key analytes, which ranks the § 143.3 SMCL table first. The second is the user's question. Results are merged and deduplicated. |
| QUERY SITE | The user's site description and water quality. |
| OUTPUT | The user's question, then the answer format: **Part A**, an 11-row table with a fixed type and allowed values for each field (process, recovery_pct, pre_treatment, blending, bypass_pct, ...) so answers can be scored automatically; **Part B**, a short explanation. See [`llm_water_treatment_recommendation_pretreatment_rag.md`](../llm_water_treatment_recommendation_pretreatment_rag.md) for the field options and the scoring rules. |

### Usage

```bash
cd rag_sample_extraction

# Command line: print the prompt (or --json for prompt + metadata; --out FILE to save it)
python prompt_builder.py build --query examples/query_example.json
python prompt_builder.py build --query-row 26 --json          # blind test on a dataset plant
python prompt_builder.py build --query-row 26 --regulation-backend none   # skip regulations (no GPU)
# Options override the query file: --top-k-plants, --top-k-regulations, --threshold,
#   --top-k-pretreatment, --pretreatment-threshold, --weak-references omit|show, --plant-tds-weight, --device cuda:1, --template FILE

# Backend: the model and data load once, then each request takes about 0.05 s on GPU
python prompt_builder.py serve --host 127.0.0.1 --port 8000 --device cuda:1
curl localhost:8000/health
curl -X POST localhost:8000/prompt -H 'Content-Type: application/json' \
     --data @examples/query_example.json
```

From Python:

```python
from prompt_builder import PromptBuilder
builder = PromptBuilder(regulation_backend="qwen")   # or "openai", or None
result = builder.build({"site": {...}, "question": "..."})
result["prompt"]          # the text to send to the LLM
```

`build()` and `POST /prompt` return the same JSON:

- `prompt`: the finished prompt text.
- `reference_mode`: `references`, `weak_references` or `no_references`.
- `best_similarity`: the score of the closest plant.
- `references`: row, name, similarity and its two components for each treatment reference.
- `pretreatment_mode`, `best_pretreatment_similarity` and `pretreatment_references`: the same
  for the `[P#]` plants, with `features_used` and `also_treatment_reference`.
- `regulations`: section, pages and score for each excerpt.
- `query_site`, `options` and `warnings` (for example, a missing hard-filter field).
- `ground_truth`: only for `query_row` queries.

A bad query gets HTTP 400 with an `{"error": ...}` message. The server is built on the Python
standard library (no extra install). It handles one request at a time through the embedding model
and listens on localhost by default. Put it behind a proper web server (for example FastAPI or
nginx) before exposing it to other users.

