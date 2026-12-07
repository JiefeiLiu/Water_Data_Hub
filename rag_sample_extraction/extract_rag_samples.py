#!/usr/bin/env python3
"""RAG sample extraction: hard-filter, then similarity, then top-k positive samples.

For a query plant, this selects the most similar existing plants from the public
dataset to use as positive few-shot examples in a prompt. Selection has two stages:

  1. HARD FILTERS (applied first, must all pass) — a candidate is only comparable
     if it shares the query's:
       - intended purpose        (PURPOSE)       — different purposes are regulated differently
       - source water            (WATER SOURCE)  — drives salinity / sodium / ion makeup
       - process family          (TYPE)          — e.g. RO behaves differently from NF
  2. SIMILARITY (on the survivors) — weighted distance over the water-quality analyte
     features (median values), log-scaled and standardized. Weights are EQUAL for
     now; the design accepts a per-analyte weight file so an expert's feature-
     importance ranking can be plugged in later without code changes.

The top-k most similar survivors are returned as the positive samples.

There are TWO similarity scores, each picking its own reference plants:

  - TREATMENT similarity (main process, recovery, concentrate): plant-reported TDS
    (weight 0.6) + salinity/ion analytes (TDS, conductance, salinity, Ca, Mg, Na, K; 0.4).
  - PRE-TREATMENT similarity: pH, temperature and turbidity only. These drive scaling,
    fouling and filtration choices and can point to different plants than salinity does.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = REPO_ROOT / "Water_quality_data" / "outputs" / "water_quality_stats_30yr_per_plant.csv"
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent / "outputs"

ID_COLUMN = "SOURCE EXCEL ROW"

# Hard-filter fields and how each categorical value is normalized for equality.
FILTER_FIELDS = ["purpose", "source", "process"]
FILTER_SOURCE_COLUMN = {"purpose": "PURPOSE", "source": "WATER SOURCE", "process": "TYPE"}

# Analyte similarity features: (name, median column, log-transform?).
# Concentrations/conductances span orders of magnitude, so they are log-scaled;
# pH is already logarithmic and temperature is linear, so both stay untransformed.
ANALYTE_FEATURES = [
    ("tds_mg_l", "tds_mg_l_median", True),
    ("spec_conductance_us_cm", "spec_conductance_us_cm_median", True),
    ("salinity_ppth", "salinity_ppth_median", True),
    ("conductivity_us_cm", "conductivity_us_cm_median", True),
    ("calcium_mg_l", "calcium_mg_l_median", True),
    ("magnesium_mg_l", "magnesium_mg_l_median", True),
    ("sodium_mg_l", "sodium_mg_l_median", True),
    ("potassium_mg_l", "potassium_mg_l_median", True),
    ("ph", "ph_median", False),
    ("temperature_deg_c", "temperature_deg_c_median", False),
    ("turbidity_ntu", "turbidity_ntu_median", True),
]

# Which analytes feed which similarity score.
PRETREATMENT_FEATURE_NAMES = ["ph", "temperature_deg_c", "turbidity_ntu"]
TREATMENT_FEATURE_NAMES = [name for name, _, _ in ANALYTE_FEATURES if name not in PRETREATMENT_FEATURE_NAMES]
# A pre-treatment match needs at least this many of the 3 features shared with the query
# (one shared feature alone is too thin to call two waters alike).
DEFAULT_PRETREATMENT_MIN_FEATURES = 2

SUMMARY_COLUMNS = [ID_COLUMN, "NAME", "STATE", "COUNTY", "TYPE", "WATER SOURCE", "PURPOSE"]

# Two similarity components are combined:
#   - plant TDS: the plant-reported raw-water TDS (a direct feed measurement), weighted higher;
#   - water quality: the WQP analyte vector (its TDS feature is the WQP median only, so TDS is
#     not counted twice).
# When either plant in a pair lacks plant TDS, that component is dropped and the weights are
# renormalized, so the score falls back to the water-quality similarity alone.
TDS_FEATURE = "tds_mg_l"
PLANT_TDS_COLUMN = "plant_tds_mg_l"
DEFAULT_PLANT_TDS_WEIGHT = 0.6


@dataclass
class Plant:
    plant_id: str
    row: dict[str, str]
    filters: dict[str, set[str]]      # normalized token sets; empty set = unknown
    features: dict[str, float | None]  # analyte name -> median value (or None if missing)
    plant_tds: float | None            # plant-reported raw-water TDS (None if not provided)


# --- normalization -----------------------------------------------------------
# Each filter value is normalized to a SET of tokens. A candidate passes a filter
# when its set shares ANY token with the query's set (set overlap), so a plant
# that lists several source waters or several process families matches on any one.

def _clean(value: str) -> str:
    value = (value or "").strip().lower()
    return "" if value in ("", "none", "n/a", "na", "null") else value


def normalize_purpose(value: str) -> set[str]:
    cleaned = _clean(value)
    return {cleaned} if cleaned else set()


# Source-water tokens that mean non-natural (treated/waste) water. These are
# canonicalized to a single "wastewater" token so their subtypes group together.
WASTEWATER_KEYWORDS = ("wastewater", "waste water", "effluent", "sewage", "sewer", "reclaimed", "wwtp")
WASTEWATER_TOKEN = "wastewater"


def normalize_source(value: str) -> set[str]:
    """Split a (possibly multi-valued) source-water string into its component types.

    Any wastewater/effluent/reclaimed subtype is collapsed to the single token
    ``wastewater`` so they match each other and can be treated as non-natural water.
    """
    text = _clean(value)
    if not text:
        return set()
    tokens: set[str] = set()
    for part in re.split(r"\s*(?:/|,|;|&|\band\b|\+)\s*", text):
        part = re.sub(r"\(.*?\)", "", part).strip()  # drop qualifiers like "(lake)"
        if not part:
            continue
        if any(keyword in part for keyword in WASTEWATER_KEYWORDS):
            tokens.add(WASTEWATER_TOKEN)
        else:
            tokens.add(part)
    return tokens


def normalize_process(value: str) -> set[str]:
    """Map a process type to the SET of coarse families it names (not just one)."""
    text = _clean(value)
    if not text:
        return set()
    families: set[str] = set()
    if "reverse osmosis" in text:
        families.add("ro")
    if "nanofiltration" in text:
        families.add("nf")
    if "electrodialysis" in text:
        families.add("ed")
    if "ultrafiltration" in text or "microfiltration" in text:
        families.add("membrane_filtration")
    if not families:
        families.add("other")
    return families


NORMALIZERS = {"purpose": normalize_purpose, "source": normalize_source, "process": normalize_process}


def parse_number(value: str) -> float | None:
    value = (value or "").strip().replace(",", "")  # tolerate thousands separators, e.g. "1,180"
    if not value:
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


# --- loading -----------------------------------------------------------------

def make_plant(row: dict[str, str], plant_id: str | None = None) -> Plant:
    """Build a Plant from a dataset-style row (also used for user queries by the prompt builder)."""
    filters = {name: NORMALIZERS[name](row.get(FILTER_SOURCE_COLUMN[name], "")) for name in FILTER_FIELDS}
    features = {name: parse_number(row.get(column, "")) for name, column, _ in ANALYTE_FEATURES}
    plant_tds = parse_number(row.get(PLANT_TDS_COLUMN, ""))  # its own similarity component
    return Plant(plant_id=row.get(ID_COLUMN, "") if plant_id is None else plant_id, row=row,
                 filters=filters, features=features, plant_tds=plant_tds)


def load_plants(dataset_path: Path) -> list[Plant]:
    with dataset_path.open(newline="", encoding="utf-8-sig") as handle:
        return [make_plant(row) for row in csv.DictReader(handle)]


def is_wastewater(source_tokens: set[str]) -> bool:
    return WASTEWATER_TOKEN in source_tokens


def load_weights(path: Path | None) -> dict[str, float]:
    weights = {name: 1.0 for name, _, _ in ANALYTE_FEATURES}  # equal by default
    if path is None:
        return weights
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        provided = {str(k): float(v) for k, v in data.items()}
    else:  # two-column CSV: analyte,weight
        provided = {}
        with path.open(newline="", encoding="utf-8-sig") as handle:
            for record in csv.DictReader(handle):
                fields = list(record.values())
                if len(fields) >= 2 and fields[1].strip():
                    provided[str(fields[0]).strip()] = float(fields[1])
    for name in weights:
        if name in provided:
            weights[name] = provided[name]
    return weights


# --- scaling + similarity ----------------------------------------------------

def transform(value: float, log: bool) -> float:
    return math.log1p(value) if log else value


def build_scaler(plants: list[Plant]) -> dict[str, tuple[float, float]]:
    """Per-analyte (mean, std) of transformed values across the dataset."""
    scaler: dict[str, tuple[float, float]] = {}
    for name, _, log in ANALYTE_FEATURES:
        vals = [transform(p.features[name], log) for p in plants if p.features[name] is not None]
        if len(vals) < 2:
            continue
        mean = sum(vals) / len(vals)
        var = sum((v - mean) ** 2 for v in vals) / (len(vals) - 1)
        std = math.sqrt(var)
        if std > 1e-12:
            scaler[name] = (mean, std)
    return scaler


def standardized(plant: Plant, scaler: dict[str, tuple[float, float]],
                 features: list[str] | None = None) -> dict[str, float]:
    z: dict[str, float] = {}
    for name, _, log in ANALYTE_FEATURES:
        if features is not None and name not in features:
            continue
        value = plant.features[name]
        if value is None or name not in scaler:
            continue
        mean, std = scaler[name]
        z[name] = (transform(value, log) - mean) / std
    return z


def build_plant_tds_scaler(plants: list[Plant]) -> tuple[float, float] | None:
    """(mean, std) of log-scaled plant-reported TDS across plants that report one."""
    vals = [math.log1p(p.plant_tds) for p in plants if p.plant_tds is not None]
    if len(vals) < 2:
        return None
    mean = sum(vals) / len(vals)
    std = math.sqrt(sum((v - mean) ** 2 for v in vals) / (len(vals) - 1))
    return (mean, std) if std > 1e-12 else None


def plant_tds_z(plant: Plant, tds_stats: tuple[float, float] | None) -> float | None:
    if plant.plant_tds is None or tds_stats is None:
        return None
    mean, std = tds_stats
    return (math.log1p(plant.plant_tds) - mean) / std


def water_quality_vector(plant: Plant, scaler: dict[str, tuple[float, float]], wastewater: bool,
                         features: list[str] | None = None) -> dict[str, float]:
    """Standardized WQP analytes (default: the treatment set); empty for wastewater, whose
    source is not natural water, so nearby-station data does not describe it."""
    return {} if wastewater else standardized(plant, scaler, TREATMENT_FEATURE_NAMES if features is None else features)


@dataclass
class Score:
    score: float                  # combined similarity in (0, 1]
    sim_plant_tds: float | None   # None when either plant lacks plant TDS
    sim_water_quality: float | None
    features_used: int            # shared WQP analytes in the water-quality component


def combined_similarity(
    query_wq: dict[str, float],
    cand_wq: dict[str, float],
    query_tds: float | None,
    cand_tds: float | None,
    weights: dict[str, float],
    plant_tds_weight: float,
) -> Score | None:
    """Weighted mix of the plant-TDS and water-quality similarities.

    score = (w * sim_plant_tds + (1 - w) * sim_water_quality) / (sum of weights present).
    A component that cannot be computed (missing plant TDS on either side, or no shared WQP
    analyte) is dropped and the remaining weight renormalized: missing data counts as "no
    evidence", not as "different". Returns None when neither component is available.
    """
    parts: list[tuple[float, float]] = []
    sim_tds = None
    if query_tds is not None and cand_tds is not None:
        sim_tds = 1.0 / (1.0 + abs(query_tds - cand_tds))
        parts.append((plant_tds_weight, sim_tds))
    sim_wq = None
    wq_score, used = similarity(query_wq, cand_wq, weights)
    if used:
        sim_wq = wq_score
        parts.append((1.0 - plant_tds_weight, sim_wq))
    weight_sum = sum(w for w, _ in parts)
    if weight_sum <= 0:
        return None
    return Score(sum(w * v for w, v in parts) / weight_sum, sim_tds, sim_wq, used)


def similarity(query_z: dict[str, float], cand_z: dict[str, float], weights: dict[str, float]) -> tuple[float, int]:
    """Gower-style weighted distance -> similarity in (0, 1]; also returns dims used."""
    weighted_sq = 0.0
    weight_sum = 0.0
    used = 0
    for name, zq in query_z.items():
        if name not in cand_z:
            continue
        w = weights.get(name, 1.0)
        weighted_sq += w * (zq - cand_z[name]) ** 2
        weight_sum += w
        used += 1
    if weight_sum == 0:
        return 0.0, 0
    distance = math.sqrt(weighted_sq / weight_sum)
    return 1.0 / (1.0 + distance), used


# --- extraction --------------------------------------------------------------

def passes_hard_filters(query: Plant, candidate: Plant, active: list[str]) -> bool:
    for name in active:
        q = query.filters[name]
        if not q:
            continue  # query value unknown -> cannot filter on it
        if not (q & candidate.filters[name]):  # pass if they share ANY token
            return False
    return True


@dataclass
class Match:
    candidate: Plant
    score: float
    features_used: int
    sim_plant_tds: float | None = None
    sim_water_quality: float | None = None


def extract_samples(
    query: Plant,
    plants: list[Plant],
    scaler: dict[str, tuple[float, float]],
    weights: dict[str, float],
    active_filters: list[str],
    top_k: int,
    bottom_k: int,
    exclude_same_county: bool,
    tds_stats: tuple[float, float] | None = None,
    plant_tds_weight: float = DEFAULT_PLANT_TDS_WEIGHT,
) -> tuple[list[Match], list[Match]]:
    """Return (top_k most similar, bottom_k least similar) from the filtered pool.

    The same hard filters gate both. The two selections never overlap: the bottom
    is taken from candidates not already in the top.
    """
    # Wastewater (non-natural) queries compare on plant TDS only (no water-quality vector);
    # a wastewater query with no plant TDS has no comparable data.
    wastewater = is_wastewater(query.filters["source"])
    query_wq = water_quality_vector(query, scaler, wastewater)
    query_tds = plant_tds_z(query, tds_stats)
    if not query_wq and query_tds is None:
        return [], []
    query_county = (query.row.get("STATE", ""), query.row.get("COUNTY", ""))
    matches: list[Match] = []
    for candidate in plants:
        if candidate.plant_id == query.plant_id:
            continue
        if exclude_same_county and (candidate.row.get("STATE", ""), candidate.row.get("COUNTY", "")) == query_county:
            continue
        if not passes_hard_filters(query, candidate, active_filters):
            continue
        result = combined_similarity(
            query_wq, water_quality_vector(candidate, scaler, wastewater),
            query_tds, plant_tds_z(candidate, tds_stats), weights, plant_tds_weight,
        )
        if result is None:
            continue
        matches.append(Match(candidate=candidate, score=result.score, features_used=result.features_used,
                             sim_plant_tds=result.sim_plant_tds, sim_water_quality=result.sim_water_quality))
    matches.sort(key=lambda m: m.score, reverse=True)

    top = matches[:top_k]
    bottom: list[Match] = []
    if bottom_k > 0:
        remaining = matches[len(top):]  # exclude everything already chosen for the top
        bottom = list(reversed(remaining[-bottom_k:]))  # least similar first
    return top, bottom


def extract_pretreatment_samples(
    query: Plant,
    plants: list[Plant],
    scaler: dict[str, tuple[float, float]],
    weights: dict[str, float],
    active_filters: list[str],
    top_k: int,
    exclude_same_county: bool,
    min_features: int = DEFAULT_PRETREATMENT_MIN_FEATURES,
) -> list[Match]:
    """Top_k plants most similar on pH, temperature and turbidity (pre-treatment references).

    Same hard filters as the treatment selection; plant TDS is not used. Candidates must share
    at least min_features of the three features with the query. Wastewater queries return none
    (their nearby-station water quality does not describe the effluent).
    """
    wastewater = is_wastewater(query.filters["source"])
    query_vec = water_quality_vector(query, scaler, wastewater, PRETREATMENT_FEATURE_NAMES)
    if len(query_vec) < min_features:
        return []
    query_county = (query.row.get("STATE", ""), query.row.get("COUNTY", ""))
    matches: list[Match] = []
    for candidate in plants:
        if candidate.plant_id == query.plant_id:
            continue
        if exclude_same_county and (candidate.row.get("STATE", ""), candidate.row.get("COUNTY", "")) == query_county:
            continue
        if not passes_hard_filters(query, candidate, active_filters):
            continue
        cand_vec = water_quality_vector(candidate, scaler, wastewater, PRETREATMENT_FEATURE_NAMES)
        score, used = similarity(query_vec, cand_vec, weights)
        if used < min_features:
            continue
        matches.append(Match(candidate=candidate, score=score, features_used=used))
    matches.sort(key=lambda m: m.score, reverse=True)
    return matches[:top_k]


def match_rows(query: Plant, matches: list[Match], selection: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for rank, match in enumerate(matches, start=1):
        record = {"query_row": query.plant_id, "selection": selection, "rank": str(rank),
                  "similarity": f"{match.score:.4f}",
                  "sim_plant_tds": "" if match.sim_plant_tds is None else f"{match.sim_plant_tds:.4f}",
                  "sim_water_quality": "" if match.sim_water_quality is None else f"{match.sim_water_quality:.4f}",
                  "features_used": str(match.features_used),
                  PLANT_TDS_COLUMN: match.candidate.row.get(PLANT_TDS_COLUMN, "")}
        for column in SUMMARY_COLUMNS:
            record[column] = match.candidate.row.get(column, "")
        for name, column, _ in ANALYTE_FEATURES:
            record[column] = match.candidate.row.get(column, "")
        out.append(record)
    return out


def output_fieldnames() -> list[str]:
    return (["query_row", "selection", "rank", "similarity", "sim_plant_tds", "sim_water_quality",
             "features_used", *SUMMARY_COLUMNS, PLANT_TDS_COLUMN]
            + [column for _, column, _ in ANALYTE_FEATURES])


def find_plant(plants: list[Plant], plant_id: str) -> Plant:
    for plant in plants:
        if plant.plant_id == plant_id:
            return plant
    raise SystemExit(f"query row {plant_id!r} not found in dataset")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET, help="Per-plant stats CSV")
    parser.add_argument("--query-row", help=f"{ID_COLUMN} of the query plant (leave-one-out). Omit with --all-queries.")
    parser.add_argument("--all-queries", action="store_true", help="Run every plant as a query (leave-one-out) and write a combined table")
    parser.add_argument("--top-k", type=int, default=5, help="Number of most-similar samples to return (default 5)")
    parser.add_argument("--pretreatment-k", type=int, default=0,
                        help="Also return this many plants most similar on pH/temperature/turbidity (selection 'pretreatment'; default 0)")
    parser.add_argument("--pretreatment-min-features", type=int, default=DEFAULT_PRETREATMENT_MIN_FEATURES,
                        help=f"Shared pre-treatment features required (of 3; default {DEFAULT_PRETREATMENT_MIN_FEATURES})")
    parser.add_argument("--bottom-k", type=int, default=0, help="Number of least-similar (dissimilar) samples to also return, from the same filtered pool (default 0)")
    parser.add_argument(
        "--filters",
        default=",".join(FILTER_FIELDS),
        help=f"Comma-separated hard filters to apply from {FILTER_FIELDS} (default all). Use 'none' to disable.",
    )
    parser.add_argument(
        "--plant-tds-weight",
        type=float,
        default=DEFAULT_PLANT_TDS_WEIGHT,
        help=(
            "Weight w in [0,1] of the plant-TDS similarity; water quality gets 1-w "
            f"(default {DEFAULT_PLANT_TDS_WEIGHT}). If either plant lacks plant TDS, that part is dropped "
            "and the score uses water quality alone. 0 = ignore plant TDS; 1 = plant TDS only."
        ),
    )
    parser.add_argument("--weights", type=Path, default=None, help="Optional analyte->weight file (json or 2-col csv); default equal weights")
    parser.add_argument("--exclude-same-county", action="store_true", help="Drop candidates in the query's own state+county (avoid shared-neighborhood leakage)")
    parser.add_argument("--output", type=Path, default=None, help="Output CSV path (default under outputs/)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not args.query_row and not args.all_queries:
        raise SystemExit("provide --query-row <id> or --all-queries")

    plants = load_plants(args.dataset)
    scaler = build_scaler(plants)
    tds_stats = build_plant_tds_scaler(plants)
    weights = load_weights(args.weights)
    if not 0.0 <= args.plant_tds_weight <= 1.0:
        raise SystemExit("--plant-tds-weight must be between 0 and 1")
    active = [] if args.filters.strip().lower() == "none" else [f.strip() for f in args.filters.split(",") if f.strip() in FILTER_FIELDS]

    print(f"Loaded {len(plants)} plants; treatment similarity over {len(TREATMENT_FEATURE_NAMES)} analytes "
          f"(+ plant TDS), pre-treatment similarity over {', '.join(PRETREATMENT_FEATURE_NAMES)}; "
          f"hard filters: {active or 'none'}", flush=True)
    print(f"Analyte weights: {'equal' if args.weights is None else args.weights.name}; "
          f"plant-TDS weight {args.plant_tds_weight:g} vs water-quality {1 - args.plant_tds_weight:g} "
          f"({sum(p.plant_tds is not None for p in plants)}/{len(plants)} plants report TDS)", flush=True)

    queries = plants if args.all_queries else [find_plant(plants, args.query_row)]
    all_records: list[dict[str, str]] = []
    for query in queries:
        query_wastewater = is_wastewater(query.filters["source"])
        if query_wastewater and query.plant_tds is None:
            if not args.all_queries:
                print(f"query row {query.plant_id} is a wastewater source with no plant TDS; "
                      f"no comparable samples in RAG", flush=True)
            continue
        if not water_quality_vector(query, scaler, query_wastewater) and query.plant_tds is None:
            if not args.all_queries:
                print(f"query row {query.plant_id} has no usable data; nothing to compare", flush=True)
            continue
        top, bottom = extract_samples(query, plants, scaler, weights, active, args.top_k, args.bottom_k,
                                      args.exclude_same_county, tds_stats, args.plant_tds_weight)
        pretreat = extract_pretreatment_samples(query, plants, scaler, weights, active, args.pretreatment_k,
                                                args.exclude_same_county, args.pretreatment_min_features) \
            if args.pretreatment_k > 0 else []
        records = match_rows(query, top, "top") + match_rows(query, bottom, "bottom") + match_rows(query, pretreat, "pretreatment")
        all_records.extend(records)
        if not args.all_queries:
            print(f"\nQuery: row {query.plant_id} — {query.row.get('NAME','')} "
                  f"({query.row.get('STATE','')}/{query.row.get('COUNTY','')}, {query.row.get('TYPE','')}, "
                  f"{query.row.get('WATER SOURCE','')}, {query.row.get('PURPOSE','')})", flush=True)

            def show(label: str, group: list[dict[str, str]]) -> None:
                for record in group:
                    print(f"  [{label}] #{record['rank']} sim={record['similarity']} "
                          f"(tds={record['sim_plant_tds'] or '  -   '} wq={record['sim_water_quality'] or '  -   '} "
                          f"feats={record['features_used']})  row {record[ID_COLUMN]:>3} {record['NAME'][:30]:30} "
                          f"{record['STATE']}/{record['COUNTY'][:9]:9} plantTDS={record[PLANT_TDS_COLUMN] or '-'}", flush=True)

            print(f"Most similar (top {args.top_k}) of {len(top)} shown:", flush=True)
            show("top", match_rows(query, top, "top"))
            if args.bottom_k > 0:
                print(f"Least similar (bottom {args.bottom_k}) of {len(bottom)} shown:", flush=True)
                show("bottom", match_rows(query, bottom, "bottom"))
            if args.pretreatment_k > 0:
                print(f"Pre-treatment references (pH / temperature / turbidity; top {args.pretreatment_k}):", flush=True)
                show("pretreat", match_rows(query, pretreat, "pretreatment"))

    if args.output:
        output_path = args.output
    elif args.all_queries:
        output_path = DEFAULT_OUTPUT_DIR / "rag_topk_all_queries.csv"
    else:
        output_path = DEFAULT_OUTPUT_DIR / f"rag_topk_query_{args.query_row}.csv"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=output_fieldnames(), extrasaction="ignore")
        writer.writeheader()
        writer.writerows(all_records)
    print(f"\nWrote {len(all_records)} match rows to {output_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
