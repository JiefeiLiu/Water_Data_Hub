#!/usr/bin/env python3
"""Regulation retrieval (classical RAG) over the documents in RAG_database/.

  build   extract text from every document, split it into section-aware chunks, embed the
          chunks, and save an index (done once; re-runs embed only new or changed chunks).
  search  embed a query with the SAME backend/model and return the most similar chunks.

Embedding backends (--backend):
  qwen    offline, Qwen/Qwen3-Embedding-4B via transformers on a local GPU (default)
  openai  API, OpenAI embeddings (text-embedding-3-small by default; needs OPENAI_API_KEY)

Vectors from different models cannot be compared, so each backend/model pair gets its own
index directory under regulation_index/, and a query is always embedded with the model that
built the index it searches.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

import numpy as np


HERE = Path(__file__).resolve().parent
DEFAULT_DOCS_DIR = HERE / "RAG_database"
DEFAULT_INDEX_ROOT = HERE / "regulation_index"
DEFAULT_MODELS = {"qwen": "Qwen/Qwen3-Embedding-4B", "openai": "text-embedding-3-small"}
# Qwen3-Embedding expects a one-sentence task instruction on queries (not on documents).
DEFAULT_INSTRUCTION = (
    "Given a question about drinking-water quality, desalination, or water treatment, "
    "retrieve the regulation passages that answer it"
)
SUPPORTED_SUFFIXES = {".pdf", ".txt", ".md"}
# Chunking modes (--chunking). "paragraph" (default): one chunk per paragraph. "section": pack a
# section's paragraphs into ~target_words chunks. Changing a config re-embeds the whole index.
CHUNK_CONFIGS = {
    "paragraph": {"version": 4, "mode": "paragraph", "min_words": 8, "max_words": 500, "overlap_words": 60},
    "section": {"version": 2, "mode": "section", "target_words": 350, "max_words": 500, "overlap_words": 60},
}
DEFAULT_CHUNKING = "paragraph"


# --- text extraction ---------------------------------------------------------------

def extract_pages(path: Path) -> list[str]:
    """Return the document's text, one string per page (layout mode keeps table rows intact)."""
    if path.suffix.lower() != ".pdf":
        return [path.read_text(encoding="utf-8", errors="replace")]
    result = subprocess.run(
        ["pdftotext", "-layout", "-enc", "UTF-8", str(path), "-"], check=True, capture_output=True
    )
    pages = result.stdout.decode("utf-8", errors="replace").split("\f")
    return pages[:-1] if pages and not pages[-1].strip() else pages


PAGE_FOOTER = re.compile(r"\s*\bpage\s+\d+\s+of\s+\d+\s*$", re.IGNORECASE)
# eCFR running heads/footers: "40 CFR 143.4", "40 CFR 143.4(b) (enhanced display)", "40 CFR 143.11 “Product” (enhanced display)"
RUNNING_CFR = re.compile(
    r"^\d+\s+CFR\s+[\d.]+(?:-[\d.]+)?(?:\([^)]*\))*(?:\s+“[^”]*”)?(?:\s+.*\(enhanced display\))?$"
)  # also '40 CFR 143.11 “Public water system”' (running head naming the current definition)
EDGE_LINES = 4  # running headers/footers sit in the first/last few lines of a page


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def clean_lines(pages: list[str]) -> list[tuple[int, str]]:
    """Drop running headers/footers; return (page_no, line) with blank lines kept as breaks."""
    edge_counts: Counter[str] = Counter()
    for page in pages:
        nonblank = [_norm(l) for l in page.splitlines() if l.strip()]
        edge_counts.update(set(nonblank[:EDGE_LINES] + nonblank[-EDGE_LINES:]))
    threshold = max(3, math.ceil(0.3 * len(pages)))
    repeated = {line for line, count in edge_counts.items() if count >= threshold}

    lines: list[tuple[int, str]] = []
    for page_no, page in enumerate(pages, start=1):
        for raw in page.splitlines():
            text = PAGE_FOOTER.sub("", raw).rstrip()
            normalized = _norm(text)
            if not normalized:
                lines.append((page_no, ""))
            elif normalized in repeated or RUNNING_CFR.match(normalized):
                continue
            else:
                lines.append((page_no, text))
    return lines


# --- section-aware chunking ----------------------------------------------------------

# A section header starts at column 0 ("§ 143.3 Title."); table-of-contents entries are
# indented and inline references ("the prohibitions in §§ 143.13 ...") don't start a line.
SECTION_HEADER = re.compile(r"^(§§?)\s*(\d+\.\d+(?:\s*-\s*\d+\.\d+)?)\s+(\S.*)$")


def split_sections(lines: list[tuple[int, str]]) -> list[dict]:
    starts: dict[str, int] = {}
    titles: dict[str, str] = {}
    for i, (_, text) in enumerate(lines):
        match = SECTION_HEADER.match(text)
        if match:
            section_id = f"{match.group(1)} {re.sub(r'\s+', '', match.group(2))}"
            starts[section_id] = i  # last occurrence wins, so duplicated headers resolve to the body
            titles[section_id] = _norm(match.group(3))
    if not starts:
        return [{"section_id": "document", "title": "", "lines": lines}]

    order = sorted(starts.items(), key=lambda item: item[1])
    sections = []
    if order[0][1] > 0:
        sections.append({"section_id": "front matter", "title": "Title, table of contents, authority",
                         "lines": lines[: order[0][1]]})
    for n, (section_id, start) in enumerate(order):
        end = order[n + 1][1] if n + 1 < len(order) else len(lines)
        sections.append({"section_id": section_id, "title": titles[section_id], "lines": lines[start + 1 : end]})
    return sections


def _paragraphs(lines: list[tuple[int, str]]) -> list[tuple[int, int, str]]:
    """Group consecutive non-blank lines into (first_page, last_page, text) paragraphs."""
    paragraphs, current = [], []
    for page_no, text in lines + [(0, "")]:
        if text.strip():
            # collapse wide layout gaps but keep a visible column separator for table rows
            current.append((page_no, re.sub(r"\s{2,}", "  ", text.strip())))
        elif current:
            paragraphs.append((current[0][0], current[-1][0], "\n".join(t for _, t in current)))
            current = []
    return paragraphs


TERMINAL = tuple('.:;!?)]”"')


def _join_page_breaks(paragraphs: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Rejoin a paragraph that a page break cut in two (it ends mid-sentence on one page)."""
    out: list[tuple[int, int, str]] = []
    for first, last, text in paragraphs:
        prev = out[-1][2].rstrip() if out else ""
        # a table continued on the next page repeats its header row ("Contaminant  Level")
        repeated_header = bool(prev) and text.splitlines()[0].strip() == prev.splitlines()[0].strip()
        continues = prev.endswith(("-", ",")) or repeated_header or (not prev.endswith(TERMINAL) and text[:1].islower())
        if out and out[-1][1] < first and continues:
            prev_first, _, prev_text = out.pop()
            out.append((prev_first, last, f"{prev_text}\n{text}"))
        else:
            out.append((first, last, text))
    return out


CITATION = re.compile(r"^\[[^\]]*\bFR\b[^\]]*\]\.?$", re.DOTALL)  # e.g. "[44 FR 42198, July 19, 1979, ...]"


def _attach_leadins_and_citations(paragraphs: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """A lead-in ending in ':' belongs to the paragraph it introduces; a bare Federal Register
    source citation belongs to the paragraph before it. Neither is useful as a chunk alone."""
    out: list[tuple[int, int, str]] = []
    leadin: tuple[int, int, str] | None = None
    for first, last, text in paragraphs:
        if leadin:
            first, text = leadin[0], f"{leadin[2]}\n{text}"
            leadin = None
        if CITATION.match(" ".join(text.split())) and out:
            f, _, t = out.pop()
            out.append((f, last, f"{t}\n{text}"))
        elif text.rstrip().endswith(":"):
            leadin = (first, last, text)
        else:
            out.append((first, last, text))
    if leadin:
        out.append(leadin)
    return out


def _merge_tiny(paragraphs: list[tuple[int, int, str]], min_words: int) -> list[tuple[int, int, str]]:
    """Attach fragments shorter than min_words (a lone table header, a citation line) to the
    following paragraph, or to the previous one at the end of a section."""
    out: list[tuple[int, int, str]] = []
    carry: tuple[int, int, str] | None = None
    for first, last, text in paragraphs:
        if carry:
            first, text = carry[0], f"{carry[2]}\n{text}"
            carry = None
        if len(text.split()) < min_words:
            carry = (first, last, text)
        else:
            out.append((first, last, text))
    if carry:
        if out:
            f, _, t = out.pop()
            out.append((f, carry[1], f"{t}\n{carry[2]}"))
        else:
            out.append(carry)
    return out


def _split_long(paragraphs: list[tuple[int, int, str]], cfg: dict) -> list[tuple[int, int, str]]:
    """Split any paragraph longer than max_words into overlapping word windows."""
    pieces: list[tuple[int, int, str]] = []
    for first, last, text in paragraphs:
        words = text.split()
        if len(words) <= cfg["max_words"]:
            pieces.append((first, last, text))
            continue
        step = cfg["max_words"] - cfg["overlap_words"]
        for i in range(0, len(words), step):
            pieces.append((first, last, " ".join(words[i : i + cfg["max_words"]])))
            if i + cfg["max_words"] >= len(words):
                break
    return pieces


def chunk_section(section: dict, cfg: dict) -> list[tuple[int, int, str]]:
    """Return (first_page, last_page, text) chunks for one section, per the chunking mode."""
    paragraphs = _join_page_breaks(_paragraphs(section["lines"]))
    if cfg["mode"] == "paragraph":
        paragraphs = _attach_leadins_and_citations(paragraphs)
        return _split_long(_merge_tiny(paragraphs, cfg["min_words"]), cfg)
    return _pack(paragraphs, cfg)


def _pack(paragraphs: list[tuple[int, int, str]], cfg: dict) -> list[tuple[int, int, str]]:
    """Section mode: pack paragraphs into ~target_words chunks with a small word overlap."""
    pieces: list[tuple[int, int, str]] = []
    for first, last, text in paragraphs:
        words = text.split()
        if len(words) <= cfg["max_words"]:
            pieces.append((first, last, text))
            continue
        step = cfg["max_words"] - cfg["overlap_words"]
        for i in range(0, len(words), step):
            pieces.append((first, last, " ".join(words[i : i + cfg["max_words"]])))
            if i + cfg["max_words"] >= len(words):
                break

    chunks: list[tuple[int, int, str]] = []
    buffer: list[tuple[int, int, str]] = []
    count = 0
    for piece in pieces:
        n = len(piece[2].split())
        if buffer and count + n > cfg["target_words"]:
            chunks.append((buffer[0][0], buffer[-1][1], "\n\n".join(p[2] for p in buffer)))
            tail = " ".join(buffer[-1][2].split()[-cfg["overlap_words"]:])
            buffer, count = [(buffer[-1][1], buffer[-1][1], tail)], len(tail.split())
        buffer.append(piece)
        count += n
    if buffer and (not chunks or count > len(buffer[0][2].split())):
        chunks.append((buffer[0][0], buffer[-1][1], "\n\n".join(p[2] for p in buffer)))
    return chunks


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "doc"


def chunk_document(path: Path, cfg: dict = CHUNK_CONFIGS[DEFAULT_CHUNKING]) -> list[dict]:
    pages = extract_pages(path)
    first_page = [l.strip() for l in pages[0].splitlines() if l.strip()] if pages else []
    document = first_page[0] if first_page else path.stem
    records = []
    for section in split_sections(clean_lines(pages)):
        if section["section_id"] == "front matter":
            continue  # title + table of contents: matches keywords but holds no rule text
        parts = chunk_section(section, cfg)
        heading = section["section_id"] if section["section_id"] in ("document", "front matter") \
            else f"{section['section_id']} {section['title']}"
        for i, (first, last, body) in enumerate(parts, start=1):
            unit = "paragraph" if cfg["mode"] == "paragraph" else "part"
            label = f"{document} — {heading}" + (f" ({unit} {i} of {len(parts)})" if len(parts) > 1 else "")
            text = f"{label}\n{body}"
            records.append({
                "chunk_id": f"{slugify(path.stem)}::{slugify(section['section_id'])}::{i}",
                "source_file": path.name,
                "document": document,
                "section_id": section["section_id"],
                "section_title": section["title"],
                "part": i,
                "parts": len(parts),
                "pages": [first, last],
                "text": text,
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            })
    return records


# --- embedding backends -------------------------------------------------------------

def _normalize(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return (matrix / np.clip(norms, 1e-12, None)).astype(np.float32)


class QwenEmbedder:
    """Offline Qwen3-Embedding via transformers: last-token pooling + L2 normalization."""

    backend = "qwen"

    def __init__(self, model: str, device: str = "auto", batch_size: int = 8, max_length: int = 8192):
        import torch
        from transformers import AutoModel, AutoTokenizer

        self.torch, self.model_name = torch, model
        self.batch_size, self.max_length = batch_size, max_length
        self.device = self._pick_device(device)
        dtype = torch.bfloat16 if self.device.startswith("cuda") else torch.float32
        try:  # use the cached copy without contacting the Hub; download only on first use
            self.tokenizer = AutoTokenizer.from_pretrained(model, padding_side="left", local_files_only=True)
            loaded = AutoModel.from_pretrained(model, dtype=dtype, local_files_only=True)
        except OSError:
            self.tokenizer = AutoTokenizer.from_pretrained(model, padding_side="left")
            loaded = AutoModel.from_pretrained(model, dtype=dtype)
        self.model = loaded.to(self.device).eval()

    def _pick_device(self, device: str) -> str:
        if device != "auto":
            return device
        if not self.torch.cuda.is_available():
            return "cpu"
        free = [self.torch.cuda.mem_get_info(i)[0] for i in range(self.torch.cuda.device_count())]
        return f"cuda:{int(np.argmax(free))}"  # the GPU with the most free memory

    def _encode(self, texts: list[str]) -> np.ndarray:
        torch = self.torch
        out = []
        for i in range(0, len(texts), self.batch_size):
            batch = self.tokenizer(texts[i : i + self.batch_size], padding=True, truncation=True,
                                   max_length=self.max_length, return_tensors="pt").to(self.device)
            with torch.inference_mode():
                hidden = self.model(**batch).last_hidden_state
            # left padding -> the last position holds each sequence's final token
            out.append(hidden[:, -1].float().cpu().numpy())
        return _normalize(np.vstack(out))

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return self._encode(texts)

    def embed_queries(self, texts: list[str], instruction: str) -> np.ndarray:
        return self._encode([f"Instruct: {instruction}\nQuery:{q}" for q in texts])


class OpenAIEmbedder:
    """OpenAI embeddings API over plain HTTP (no SDK). Reads OPENAI_API_KEY / OPENAI_BASE_URL."""

    backend = "openai"

    def __init__(self, model: str, batch_size: int = 100, timeout: int = 60):
        self.model_name, self.batch_size, self.timeout = model, batch_size, timeout
        self.api_key = os.environ.get("OPENAI_API_KEY", "")
        if not self.api_key:
            raise SystemExit("OPENAI_API_KEY is not set; it is required for --backend openai")
        base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.url = f"{base}/embeddings"

    def _post(self, inputs: list[str]) -> list[list[float]]:
        body = json.dumps({"model": self.model_name, "input": inputs}).encode("utf-8")
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        for attempt in range(5):
            try:
                request = urllib.request.Request(self.url, data=body, headers=headers)
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    data = json.load(response)["data"]
                return [item["embedding"] for item in sorted(data, key=lambda item: item["index"])]
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 502, 503, 504) and attempt < 4:
                    time.sleep(2 ** attempt)
                    continue
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                raise SystemExit(f"OpenAI embeddings request failed ({exc.code}): {detail}") from None
        raise SystemExit("OpenAI embeddings request failed after retries")

    def _encode(self, texts: list[str]) -> np.ndarray:
        vectors = []
        for i in range(0, len(texts), self.batch_size):
            vectors.extend(self._post(texts[i : i + self.batch_size]))
        return _normalize(np.asarray(vectors, dtype=np.float32))

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return self._encode(texts)

    def embed_queries(self, texts: list[str], instruction: str) -> np.ndarray:
        return self._encode(texts)  # OpenAI embedding models take no task instruction


def make_embedder(backend: str, model: str, device: str = "auto", batch_size: int | None = None):
    if backend == "qwen":
        return QwenEmbedder(model, device=device, batch_size=batch_size or 8)
    if backend == "openai":
        return OpenAIEmbedder(model, batch_size=batch_size or 100)
    raise SystemExit(f"unknown backend {backend!r}")


# --- index build / load / search -----------------------------------------------------

def index_dir(index_root: Path, backend: str, model: str) -> Path:
    return index_root / f"{backend}__{slugify(model)}"


def load_index(path: Path) -> tuple[dict, list[dict], np.ndarray]:
    meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
    with (path / "chunks.jsonl").open(encoding="utf-8") as handle:
        chunks = [json.loads(line) for line in handle]
    return meta, chunks, np.load(path / "embeddings.npy")


def build(docs_dir: Path, index_root: Path, backend: str, model: str, device: str, batch_size: int | None,
          chunking: str = DEFAULT_CHUNKING) -> Path:
    cfg = CHUNK_CONFIGS[chunking]
    files = sorted(p for p in docs_dir.iterdir() if p.suffix.lower() in SUPPORTED_SUFFIXES)
    if not files:
        raise SystemExit(f"no .pdf/.txt/.md documents in {docs_dir}")
    chunks, documents = [], []
    for path in files:
        records = chunk_document(path, cfg)
        chunks.extend(records)
        documents.append({"file": path.name, "chunks": len(records),
                          "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})

    out = index_dir(index_root, backend, model)
    cache: dict[str, np.ndarray] = {}
    if (out / "meta.json").exists():
        old_meta, old_chunks, old_vectors = load_index(out)
        if old_meta.get("chunk_config") == cfg:
            cache = {c["sha256"]: old_vectors[i] for i, c in enumerate(old_chunks)}

    todo = [c for c in chunks if c["sha256"] not in cache]
    if todo:  # load the model only when something actually needs embedding
        embedder = make_embedder(backend, model, device, batch_size)
        vectors = embedder.embed_documents([c["text"] for c in todo])
        cache.update({c["sha256"]: vectors[i] for i, c in enumerate(todo)})
    matrix = np.vstack([cache[c["sha256"]] for c in chunks]).astype(np.float32)

    out.mkdir(parents=True, exist_ok=True)
    with (out / "chunks.jsonl").open("w", encoding="utf-8") as handle:
        for chunk in chunks:
            handle.write(json.dumps(chunk, ensure_ascii=False) + "\n")
    np.save(out / "embeddings.npy", matrix)
    meta = {"backend": backend, "model": model, "dim": int(matrix.shape[1]), "n_chunks": len(chunks),
            "chunk_config": cfg, "query_instruction": DEFAULT_INSTRUCTION if backend == "qwen" else None,
            "built_at": dt.datetime.now().isoformat(timespec="seconds"), "documents": documents}
    (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"Indexed {len(files)} document(s), {len(chunks)} chunks (embedded {len(todo)}, reused "
          f"{len(chunks) - len(todo)}), dim {matrix.shape[1]} -> {out}")
    return out


STOPWORDS = set("""a an the of to in for on at by is are be was were what which who how when where why
does do did can could should would may must shall it its this that these those and or with as from
any all per than then there their our your my me we you allowed allow""".split())


def _terms(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", text.lower()) if t not in STOPWORDS]


def _stem(term: str) -> str:
    return term[:5] if term.isalpha() and len(term) > 5 else term  # "monitoring" ~ "monitored"


def highlight(text: str, query: str, max_lines: int = 2) -> str:
    """The chunk lines sharing the most query terms (shown in document order), for previews.

    Falls back to the opening lines when no line shares a term. Purely for display: ranking
    is done by the embeddings, not by this word overlap.
    """
    query_stems = {_stem(t) for t in _terms(query)}
    lines = [l.strip() for l in text.split("\n", 1)[-1].splitlines() if l.strip()]  # skip the label line
    if not lines:
        return ""
    overlap = [len(query_stems & {_stem(t) for t in _terms(line)}) for line in lines]
    ranked = sorted(range(len(lines)), key=lambda i: (-overlap[i], i))  # most overlap, then earliest
    chosen = sorted(i for i in ranked[:max_lines] if overlap[i] > 0)    # back into document order
    if not chosen:
        return " ".join(lines[:max_lines])
    return " … ".join(lines[i] for i in chosen)


class RegulationRetriever:
    """Load an index once and answer many queries (keeps the embedding model in memory)."""

    def __init__(self, backend: str = "qwen", model: str | None = None, index_root: Path = DEFAULT_INDEX_ROOT,
                 device: str = "auto", instruction: str = DEFAULT_INSTRUCTION):
        model = model or DEFAULT_MODELS[backend]
        path = index_dir(index_root, backend, model)
        if not (path / "meta.json").exists():
            raise SystemExit(f"no index at {path}; run: python {Path(__file__).name} build --backend {backend}")
        self.meta, self.chunks, self.vectors = load_index(path)
        self.instruction = instruction
        self.embedder = make_embedder(backend, model, device)

    def search(self, query: str, top_k: int = 5) -> list[dict]:
        query_vector = self.embedder.embed_queries([query], self.instruction)[0]
        scores = self.vectors @ query_vector  # cosine similarity: all vectors are unit length
        best = np.argsort(-scores)[:top_k]
        return [{**self.chunks[i], "score": float(scores[i]), "rank": rank,
                 "highlight": highlight(self.chunks[i]["text"], query)}
                for rank, i in enumerate(best, start=1)]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "search"):
        p = sub.add_parser(name)
        p.add_argument("--backend", choices=sorted(DEFAULT_MODELS), default="qwen", help="embedding backend (default qwen)")
        p.add_argument("--model", default=None, help="model name (default: Qwen/Qwen3-Embedding-4B or text-embedding-3-small)")
        p.add_argument("--index-root", type=Path, default=DEFAULT_INDEX_ROOT, help="where indexes are stored")
        p.add_argument("--device", default="auto", help="qwen only: cuda:0, cuda:1, cpu, or auto (GPU with most free memory)")
        if name == "build":
            p.add_argument("--docs-dir", type=Path, default=DEFAULT_DOCS_DIR, help="folder of .pdf/.txt/.md documents")
            p.add_argument("--batch-size", type=int, default=None, help="embedding batch size")
            p.add_argument("--chunking", choices=sorted(CHUNK_CONFIGS), default=DEFAULT_CHUNKING,
                           help="paragraph = one chunk per paragraph (default); section = ~350-word parts")
        else:
            p.add_argument("query", nargs="+", help="question(s) to search for")
            p.add_argument("--top-k", type=int, default=5)
            p.add_argument("--instruction", default=DEFAULT_INSTRUCTION, help="qwen only: query task instruction")
            p.add_argument("--json", action="store_true", help="print results as JSON (for prompt assembly)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    model = args.model or DEFAULT_MODELS[args.backend]
    if args.command == "build":
        build(args.docs_dir, args.index_root, args.backend, model, args.device, args.batch_size, args.chunking)
        return 0
    retriever = RegulationRetriever(args.backend, model, args.index_root, args.device, args.instruction)
    results = {q: retriever.search(q, args.top_k) for q in args.query}
    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
        return 0
    for query, hits in results.items():
        print(f"\nQuery: {query}")
        for hit in hits:
            pages = f"p.{hit['pages'][0]}" + (f"-{hit['pages'][1]}" if hit["pages"][1] != hit["pages"][0] else "")
            snippet = " ".join(hit["highlight"].split())
            snippet = snippet if len(snippet) <= 220 else snippet[:217] + "..."
            print(f"  #{hit['rank']} {hit['score']:.3f}  {hit['section_id']} {hit['section_title'][:48]} "
                  f"({hit['part']}/{hit['parts']}, {pages})\n      {snippet}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
