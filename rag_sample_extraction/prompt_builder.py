#!/usr/bin/env python3
"""Turn a user query into a complete LLM prompt (and serve it as a backend).

A query describes the site to evaluate (purpose, source water, plant TDS, water quality, ...)
plus an optional free-text question. The builder adds two kinds of retrieved context:

  - reference plants  : the most similar existing plants (extract_rag_samples.py), shown with
                        how they treat their water, gated by a similarity threshold;
  - regulation excerpts: the most relevant passages from RAG_database/ (regulation_rag.py).

and fills them into prompt_templates/treatment_recommendation.txt.

  python prompt_builder.py build --query examples/query_example.json     # prompt to stdout
  python prompt_builder.py build --query-row 26 --json                    # test on a dataset plant
  python prompt_builder.py serve --port 8000                              # POST /prompt backend

Query JSON (every field optional except what similarity needs: plant TDS and/or water quality):

  {"question": "How should this water be treated?",
   "site": {"name": "...", "owner": "...", "city": "...", "state": "FL", "county": "Lee",
            "latitude": 26.69, "longitude": -81.99,
            "purpose": "Drinking water", "water_source": "Groundwater",
            "process": null,                      # only if one is already chosen (hard filter)
            "capacity_mgd": 12, "concentrate_disposal": "Deep well injection",
            "plant_tds_mg_l": 2700,
            "water_quality": {"tds_mg_l": 318, "calcium_mg_l": {"median": 84, "min": 11, "max": 714}}},
   "options": {"top_k_plants": 3, "top_k_regulations": 3, "similarity_threshold": 0.5,
               "weak_references": "omit", "plant_tds_weight": 0.6}}
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import extract_rag_samples as plants_rag


HERE = Path(__file__).resolve().parent
DEFAULT_TEMPLATE = HERE / "prompt_templates" / "treatment_recommendation.txt"
DEFAULT_DETAILS = plants_rag.REPO_ROOT / "public_data" / "metadata" / "report207appendixA_all_tables_labeled_acc.csv"

DEFAULT_OPTIONS = {
    "top_k_plants": 3,
    "top_k_regulations": 3,
    "similarity_threshold": 0.5,
    "weak_references": "omit",   # below-threshold plants: "omit" (no references) or "show" (labeled)
    "plant_tds_weight": plants_rag.DEFAULT_PLANT_TDS_WEIGHT,
}

# (feature name used by the similarity, display label, unit)
ANALYTES = [
    ("tds_mg_l", "Total dissolved solids", "mg/L"),
    ("spec_conductance_us_cm", "Specific conductance", "µS/cm"),
    ("salinity_ppth", "Salinity", "ppth"),
    ("conductivity_us_cm", "Conductivity", "µS/cm"),
    ("calcium_mg_l", "Calcium", "mg/L"),
    ("magnesium_mg_l", "Magnesium", "mg/L"),
    ("sodium_mg_l", "Sodium", "mg/L"),
    ("potassium_mg_l", "Potassium", "mg/L"),
    ("ph", "pH", ""),
    ("temperature_deg_c", "Temperature", "°C"),
    ("turbidity_ntu", "Turbidity", "NTU"),
]
ANALYTE_NAMES = {name for name, _, _ in ANALYTES}

# Operational fields of a reference plant, shown under "HOW IT IS TREATED". For a dataset plant
# used as a query these are withheld from the prompt and returned as ground truth instead.
TREATMENT_FIELDS = [
    ("Process", "TYPE"),
    ("Recovery", "MEMBRANE RECOVERY (%)"),
    ("Feed pressure", "FEED PRESSURE TO DESAL (psi)"),
    ("Pre-treatment", "PRE-TREATMENT"),
    ("Blending", "BLENDING?"),
    ("Blend ratio", "BLEND RATIO (PERMEATE : OTHER)"),
    ("Permeate TDS", "PERMEATE TDS OR CONDUCTIVITY"),
    ("Post-treatment", "PERMEATE POST-TREATMENT"),
    ("Concentrate", "DISPOSAL CONCENTRATE"),
    ("Concentrate post-treatment", "CONCENTRATE POST-TREATMENT"),
]

TREATMENT_UNITS = {"Recovery": "%", "Feed pressure": "psi"}

RULE = "═" * 72


class QueryError(ValueError):
    """A problem with the query itself (reported to API callers as HTTP 400)."""


# --- small formatting helpers ---------------------------------------------------------

def _val(value) -> str:
    text = "" if value is None else str(value).strip()
    return "" if text.lower() in ("", "none", "n/a", "na", "null") else text


def _num(value) -> float | None:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _fmt(value) -> str:
    v = _num(value)
    if v is None:
        return _val(value)
    if abs(v) >= 100:
        return f"{v:,.0f}"
    if abs(v) >= 10:
        return f"{v:.1f}".rstrip("0").rstrip(".")
    return f"{v:.2f}".rstrip("0").rstrip(".")


def _stat_text(stats: dict, unit: str) -> str:
    """'318 mg/L [0.5–281,610]' from {'median','min','max'}."""
    median = _fmt(stats.get("median"))
    if not median:
        return ""
    text = f"{median} {unit}".strip()
    lo, hi = _fmt(stats.get("min")), _fmt(stats.get("max"))
    return f"{text} [{lo}–{hi}]" if lo and hi else text


def _water_quality_line(water_quality: dict) -> str:
    parts = []
    for name, label, unit in ANALYTES:
        stats = water_quality.get(name)
        text = _stat_text(stats, unit) if stats else ""
        if text:
            parts.append(f"{label} {text}")
    return "; ".join(parts)


def _treatment_value(label: str, value) -> str:
    """Display a treatment field: round long floats, add the unit when the value is a bare number/range."""
    text = _val(value)
    if _num(text) is not None and "." in text and len(text) > 6:
        text = _fmt(text)
    unit = TREATMENT_UNITS.get(label)
    if unit and text and text[-1].isdigit():
        text = f"{text} {unit}" if unit != "%" else f"{text}%"
    return text


def _wrap(prefix: str, text: str, width: int = 96, indent: str = "    ") -> list[str]:
    words, lines, line = text.split(), [], prefix
    for word in words:
        if len(line) + len(word) + 1 > width and line.strip():
            lines.append(line)
            line = indent + word
        else:
            line = f"{line} {word}" if line.strip() else f"{line}{word}"
    if line.strip():
        lines.append(line)
    return lines


# --- the builder ------------------------------------------------------------------------

class PromptBuilder:
    """Holds the plant dataset (and, optionally, the regulation retriever) for many queries."""

    def __init__(self, dataset: Path = plants_rag.DEFAULT_DATASET, details: Path = DEFAULT_DETAILS,
                 template: Path = DEFAULT_TEMPLATE, regulation_backend: str | None = "qwen",
                 regulation_model: str | None = None, device: str = "auto"):
        self.plants = plants_rag.load_plants(dataset)
        self.by_id = {p.plant_id: p for p in self.plants}
        self.scaler = plants_rag.build_scaler(self.plants)
        self.tds_stats = plants_rag.build_plant_tds_scaler(self.plants)
        self.weights = plants_rag.load_weights(None)
        with details.open(newline="", encoding="utf-8-sig") as handle:
            self.details = {row[plants_rag.ID_COLUMN]: row for row in csv.DictReader(handle)}
        self.template = template.read_text(encoding="utf-8")
        self.regulations = None
        if regulation_backend and regulation_backend != "none":
            from regulation_rag import RegulationRetriever  # loads the embedding model once
            self.regulations = RegulationRetriever(regulation_backend, regulation_model, device=device)

    # ----- query parsing

    def _site_from_row(self, row_id: str, with_process: bool) -> tuple[dict, dict]:
        """A blind query site from a dataset plant, plus its ground-truth treatment train."""
        if row_id not in self.by_id:
            raise QueryError(f"query_row {row_id!r} is not in the dataset")
        stats, info = self.by_id[row_id].row, self.details.get(row_id, {})
        water_quality = {
            name: {"median": stats.get(f"{name}_median"), "min": stats.get(f"{name}_min"),
                   "max": stats.get(f"{name}_max")}
            for name, _, _ in ANALYTES if _val(stats.get(f"{name}_median"))
        }
        site = {
            "name": info.get("NAME") or stats.get("NAME"), "owner": info.get("OWNER"), "city": info.get("CITY"),
            "state": stats.get("STATE"), "county": stats.get("COUNTY"),
            "latitude": stats.get("ACC_X"), "longitude": stats.get("ACC_Y"),
            "purpose": stats.get("PURPOSE"), "water_source": stats.get("WATER SOURCE"),
            "process": stats.get("TYPE") if with_process else None,
            "capacity_mgd": stats.get("MGD MAX"), "concentrate_disposal": info.get("DISPOSAL CONCENTRATE"),
            "plant_tds_mg_l": stats.get("plant_tds_mg_l"), "water_quality": water_quality,
            "_provenance": f"row {row_id} 30-yr near-site aggregate, standing in for user-provided values",
        }
        truth = {label: _treatment_value(label, info.get(column)) for label, column in TREATMENT_FIELDS
                 if _val(info.get(column))}
        return site, truth

    @staticmethod
    def _normalize_water_quality(raw: dict) -> dict:
        unknown = sorted(set(raw) - ANALYTE_NAMES)
        if unknown:
            raise QueryError(f"unknown water_quality keys {unknown}; expected some of {sorted(ANALYTE_NAMES)}")
        out = {}
        for name, value in raw.items():
            stats = value if isinstance(value, dict) else {"median": value}
            if _num(stats.get("median")) is None:
                raise QueryError(f"water_quality.{name} needs a numeric value (or a 'median')")
            out[name] = stats
        return out

    def _query_plant(self, site: dict, plant_id: str):
        row = {
            plants_rag.ID_COLUMN: plant_id, "NAME": _val(site.get("name")),
            "STATE": _val(site.get("state")), "COUNTY": _val(site.get("county")),
            "PURPOSE": _val(site.get("purpose")), "WATER SOURCE": _val(site.get("water_source")),
            "TYPE": _val(site.get("process")),
            plants_rag.PLANT_TDS_COLUMN: _val(site.get("plant_tds_mg_l")),
        }
        for name, stats in site.get("water_quality", {}).items():
            row[f"{name}_median"] = _val(stats.get("median"))
        return plants_rag.make_plant(row, plant_id=plant_id)

    # ----- retrieval

    def _reference_plants(self, query_plant, opts: dict) -> tuple[list, str, float | None]:
        top, _ = plants_rag.extract_samples(
            query_plant, self.plants, self.scaler, self.weights, plants_rag.FILTER_FIELDS,
            opts["top_k_plants"], 0, False, self.tds_stats, opts["plant_tds_weight"],
        )
        best = top[0].score if top else None
        strong = [m for m in top if m.score >= opts["similarity_threshold"]]
        if strong:
            return strong, "references", best
        if top and opts["weak_references"] == "show":
            return top, "weak_references", best
        return [], "no_references", best

    def _regulation_hits(self, site: dict, question: str, top_k: int) -> list[dict]:
        if self.regulations is None or top_k <= 0:
            return []
        # The default query names the analytes so the standards table itself ranks first.
        purpose = (_val(site.get("purpose")) or "drinking water").lower()
        default = (f"Secondary maximum contaminant levels for total dissolved solids, chloride, sulfate, pH, "
                   f"iron and manganese that treated {purpose} must meet")
        queries = [default] + ([question] if question else [])
        best: dict[str, dict] = {}
        for query in queries:
            for hit in self.regulations.search(query, top_k=top_k):
                if hit["chunk_id"] not in best or hit["score"] > best[hit["chunk_id"]]["score"]:
                    best[hit["chunk_id"]] = hit
        return sorted(best.values(), key=lambda h: -h["score"])[:top_k]

    # ----- rendering

    def _render_reference(self, label: str, match, low: bool) -> list[str]:
        stats, info = match.candidate.row, self.details.get(match.candidate.plant_id, {})
        place = ", ".join(x for x in (_val(info.get("CITY")), _val(stats.get("COUNTY")), _val(stats.get("STATE"))) if x)
        tag = f"similarity {match.score:.2f}" + (" — LOW SIMILARITY" if low else "")
        lines = [f"[{label}] {_val(stats.get('NAME'))} — {place}   | {tag}"]
        head = [f"Purpose: {_val(stats.get('PURPOSE')).lower()}", f"Source: {_val(stats.get('WATER SOURCE')).lower()}"]
        if _val(stats.get("RAW WATER TDS OR CONDUCTIVITY")):
            head.append(f"Raw TDS: {_val(stats.get('RAW WATER TDS OR CONDUCTIVITY'))}")
        if _val(stats.get("MGD MAX")):
            head.append(f"Capacity: {_fmt(stats.get('MGD MAX'))} MGD")
        lines.append("  " + " | ".join(head))
        wq = {name: {"median": stats.get(f"{name}_median"), "min": stats.get(f"{name}_min"),
                     "max": stats.get(f"{name}_max")} for name, _, _ in ANALYTES}
        wq_line = _water_quality_line(wq)
        if wq_line:
            lines += _wrap("  Source water (30-yr near-site median [min–max]):", wq_line)
        treatment = [f"{name}: {_treatment_value(name, info.get(column))}" for name, column in TREATMENT_FIELDS
                     if _val(info.get(column))]
        if treatment:
            lines.append("  HOW IT IS TREATED:")
            lines += _wrap("   ", " | ".join(treatment), indent="    ")
        return lines

    def _references_section(self, matches: list, mode: str, best: float | None, threshold: float) -> str:
        if mode == "no_references":
            best_text = f"{best:.2f}" if best is not None else "none (no comparable plant)"
            return "\n".join([
                RULE, "REFERENCE PLANTS", RULE,
                f"No similar reference plants found: no plant in the dataset passed the {threshold:g} similarity",
                f"threshold for this query (best match: {best_text}). Recommend a treatment approach from first",
                "principles and state clearly that this recommendation is NOT supported by any reference plant,",
                "so it carries lower confidence and should be validated against site-specific data.",
            ])
        low = mode == "weak_references"
        title = (f"REFERENCE PLANTS — LOW SIMILARITY (all below the {threshold:g} threshold; directional context only)"
                 if low else f"REFERENCE PLANTS ({len(matches)} most similar; all above the {threshold:g} threshold)")
        lines = [RULE, title, RULE]
        for i, match in enumerate(matches, start=1):
            lines += self._render_reference(f"R{i}", match, low) + [""]
        return "\n".join(lines).rstrip()

    @staticmethod
    def _regulations_section(hits: list[dict]) -> str:
        lines = [RULE, "REGULATION EXCERPTS (retrieved from the regulation database; cite as [G#])", RULE]
        if not hits:
            return "\n".join(lines + ["No regulation excerpts were retrieved for this query."])
        for i, hit in enumerate(hits, start=1):
            first, last = hit["pages"]
            pages = f"p.{first}" + (f"–{last}" if last != first else "")
            lines.append(f"[G{i}] {hit['document']} — {hit['section_id']} {hit['section_title']} ({pages})")
            body = hit["text"].split("\n", 1)[-1]
            lines += ["  " + line for line in body.splitlines() if line.strip()] + [""]
        return "\n".join(lines).rstrip()

    @staticmethod
    def _query_section(site: dict) -> str:
        lines = [RULE, "QUERY SITE (recommend how to treat this water)", RULE]
        name = _val(site.get("name")) or "Query site"
        place = ", ".join(x for x in (_val(site.get("city")), _val(site.get("county")), _val(site.get("state"))) if x)
        lat, lon = _num(site.get("latitude")), _num(site.get("longitude"))
        coords = f" (lat {lat:.3f}, lon {lon:.3f})" if lat is not None and lon is not None else ""
        lines.append(f"  Site: {name}" + (f" — {place}" if place else "") + coords)
        if _val(site.get("owner")):
            lines.append(f"  Owner: {_val(site.get('owner'))}")
        facts = []
        for label, key in (("Purpose", "purpose"), ("Source", "water_source")):
            if _val(site.get(key)):
                facts.append(f"{label}: {_val(site.get(key)).lower()}")
        if _val(site.get("capacity_mgd")):
            facts.append(f"Needed capacity: ~{_fmt(site.get('capacity_mgd'))} MGD")
        if facts:
            lines.append("  " + " | ".join(facts))
        if _val(site.get("concentrate_disposal")):
            lines.append(f"  Available concentrate disposal: {_val(site.get('concentrate_disposal')).lower()}")
        if _val(site.get("plant_tds_mg_l")):
            lines.append(f"  Raw-water TDS (plant-reported): {_fmt(site.get('plant_tds_mg_l'))} mg/L")
        wq_line = _water_quality_line(site.get("water_quality", {}))
        if wq_line:
            provenance = site.get("_provenance", "user-provided")
            lines += _wrap(f"  Source water ({provenance}; median [min–max] where given):", wq_line)
        if _val(site.get("process")):
            lines.append(f"  Process under consideration: {_val(site.get('process'))}")
        else:
            lines.append("  (No treatment process has been chosen — recommend one.)")
        return "\n".join(lines)

    # ----- public entry point

    def build(self, query: dict) -> dict:
        """Build the prompt for one query. Returns the prompt plus what went into it."""
        if not isinstance(query, dict):
            raise QueryError("query must be a JSON object")
        opts = {**DEFAULT_OPTIONS, **(query.get("options") or {})}
        unknown = sorted(set(opts) - set(DEFAULT_OPTIONS))
        if unknown:
            raise QueryError(f"unknown options {unknown}")
        if opts["weak_references"] not in ("omit", "show"):
            raise QueryError("options.weak_references must be 'omit' or 'show'")
        question = _val(query.get("question"))
        truth = None

        if _val(query.get("query_row")):
            row_id = _val(query.get("query_row"))
            site, truth = self._site_from_row(row_id, bool(query.get("with_process")))
            plant_id = row_id  # excludes the plant itself from its own references
        else:
            site = dict(query.get("site") or {})
            if not site:
                raise QueryError("provide 'site' (or 'query_row' to test on a dataset plant)")
            site["water_quality"] = self._normalize_water_quality(site.get("water_quality") or {})
            plant_id = "__query__"

        warnings = []
        for key in ("purpose", "water_source"):
            if not _val(site.get(key)):
                warnings.append(f"site.{key} is missing, so that hard filter is skipped")
        if not site["water_quality"] and _num(site.get("plant_tds_mg_l")) is None:
            warnings.append("no plant TDS or water quality given, so no reference plants can be compared")
        if self.regulations is None:
            warnings.append("regulation retrieval is disabled")

        query_plant = self._query_plant(site, plant_id)
        matches, mode, best = self._reference_plants(query_plant, opts)
        hits = self._regulation_hits(site, question, opts["top_k_regulations"])

        prompt = self.template
        for key, value in {
            "THRESHOLD": f"{opts['similarity_threshold']:g}",
            "REFERENCES": self._references_section(matches, mode, best, opts["similarity_threshold"]),
            "REGULATIONS": self._regulations_section(hits),
            "QUERY_SITE": self._query_section(site),
            "QUESTION": f"User question: {question}\n" if question else "",
        }.items():
            prompt = prompt.replace("{{" + key + "}}", value)

        result = {
            "prompt": prompt,
            "reference_mode": mode,
            "best_similarity": best,
            "references": [
                {"label": f"R{i}", "row": m.candidate.plant_id, "name": _val(m.candidate.row.get("NAME")),
                 "similarity": round(m.score, 4), "sim_plant_tds": m.sim_plant_tds,
                 "sim_water_quality": m.sim_water_quality, "low_similarity": mode == "weak_references"}
                for i, m in enumerate(matches, start=1)
            ],
            "regulations": [
                {"label": f"G{i}", "source_file": h["source_file"], "section_id": h["section_id"],
                 "section_title": h["section_title"], "pages": h["pages"], "score": round(h["score"], 4)}
                for i, h in enumerate(hits, start=1)
            ],
            "query_site": {k: v for k, v in site.items() if not k.startswith("_")},
            "options": opts,
            "warnings": warnings,
        }
        if truth is not None:
            result["ground_truth"] = truth  # never placed in the prompt
        return result


# --- backend --------------------------------------------------------------------------

MAX_BODY_BYTES = 1_000_000


def make_handler(builder: PromptBuilder):
    lock = threading.Lock()  # one query at a time through the embedding model

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"status": "ok", "plants": len(builder.plants),
                                 "regulations": builder.regulations is not None})
            else:
                self._send(404, {"error": "use GET /health or POST /prompt"})

        def do_POST(self):
            if self.path != "/prompt":
                self._send(404, {"error": "use POST /prompt"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY_BYTES:
                self._send(400, {"error": f"send a JSON body of 1..{MAX_BODY_BYTES} bytes"})
                return
            try:
                query = json.loads(self.rfile.read(length))
                with lock:
                    self._send(200, builder.build(query))
            except (json.JSONDecodeError, QueryError) as exc:
                self._send(400, {"error": str(exc)})
            except Exception as exc:  # keep serving; report the failure to the caller
                self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

        def log_message(self, fmt, *args):
            sys.stderr.write(f"[prompt-builder] {self.address_string()} {fmt % args}\n")

    return Handler


# --- CLI ------------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "serve"):
        p = sub.add_parser(name)
        p.add_argument("--regulation-backend", choices=["qwen", "openai", "none"], default="qwen",
                       help="embedding backend for regulation retrieval (none = skip; faster, no GPU)")
        p.add_argument("--regulation-model", default=None, help="override the regulation embedding model")
        p.add_argument("--device", default="auto", help="qwen device: auto, cuda:0, cuda:1, cpu")
        p.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE, help="prompt template file")
        if name == "build":
            src = p.add_mutually_exclusive_group(required=True)
            src.add_argument("--query", type=Path, help="query JSON file")
            src.add_argument("--query-row", help="build a blind query from this dataset plant (testing)")
            p.add_argument("--with-process", action="store_true", help="with --query-row: reveal and filter on the process")
            p.add_argument("--top-k-plants", type=int)
            p.add_argument("--top-k-regulations", type=int)
            p.add_argument("--threshold", type=float, dest="similarity_threshold")
            p.add_argument("--weak-references", choices=["omit", "show"])
            p.add_argument("--plant-tds-weight", type=float)
            p.add_argument("--out", type=Path, help="also write the prompt text to this file")
            p.add_argument("--json", action="store_true", help="print the full result JSON instead of the prompt")
        else:
            p.add_argument("--host", default="127.0.0.1")
            p.add_argument("--port", type=int, default=8000)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    backend = None if args.regulation_backend == "none" else args.regulation_backend
    builder = PromptBuilder(template=args.template, regulation_backend=backend,
                            regulation_model=args.regulation_model, device=args.device)
    if args.command == "serve":
        server = ThreadingHTTPServer((args.host, args.port), make_handler(builder))
        print(f"Prompt builder listening on http://{args.host}:{args.port}  (POST /prompt, GET /health)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0

    query = json.loads(args.query.read_text(encoding="utf-8")) if args.query else \
        {"query_row": args.query_row, "with_process": args.with_process}
    overrides = {k: getattr(args, k) for k in ("top_k_plants", "top_k_regulations", "similarity_threshold",
                                                "weak_references", "plant_tds_weight") if getattr(args, k) is not None}
    if overrides:
        query["options"] = {**(query.get("options") or {}), **overrides}
    try:
        result = builder.build(query)
    except QueryError as exc:
        raise SystemExit(f"query error: {exc}")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(result["prompt"], encoding="utf-8")
    print(json.dumps(result, indent=2, ensure_ascii=False) if args.json else result["prompt"])
    for warning in result["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
