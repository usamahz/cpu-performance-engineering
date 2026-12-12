"""Build the isolated library fixture for the shared-search POC, and the
reference ("golden") answers of the patched Python retriever over it.

The fixture is made only of this repository's own tracked text (README, notes,
benchmark sources and raw results), stored through the package's own chunker
and Store, and embedded with the same model the server uses. Nothing is
fetched and no existing library is read.

    python scripts/build_fixture.py --out DIR [--replicas N] [--no-golden]

DIR/data/library.sqlite   the library (pass DIR/data as --data-dir)
DIR/queries.json          the base questions used by parity and load tests
DIR/golden.json           Python Retriever answers, plans and query embeddings
DIR/golden-stable-ties.json  the same, with equal similarities ordered by passage id
src/constants.json        (with --constants) word lists the Rust port embeds
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
MCP = HERE.parents[2]  # misc/mcp
REPO = MCP.parents[1]
sys.path.insert(0, str(MCP / "src"))

from cpu_perf import text as tx  # noqa: E402
from cpu_perf.corpus import load  # noqa: E402
from cpu_perf.library.chunk import chunk  # noqa: E402
from cpu_perf.library.embed import DEFAULT_MODEL, Model2VecEmbedder  # noqa: E402
from cpu_perf.library.extract import Extracted, Segment  # noqa: E402
from cpu_perf.library.retrieve import Retriever  # noqa: E402
from cpu_perf.library.store import Store  # noqa: E402
from cpu_perf.locate import locate  # noqa: E402

BASE = "https://fixture.invalid/"
SUFFIXES = (".md", ".c", ".h", ".txt", ".sh")
HEADING = re.compile(r"^#{1,6}\s+(.*)$")

EXTRA_QUERIES = [
    "cycle_activity.stalls_l3_miss",
    "-fno-omit-frame-pointer perf record call stacks",
    "CLOCK_MONOTONIC_RAW timer overhead",
    "alignas(64) padding between counters",
    "L1-dcache-load-misses per iteration",
    "memory_order_relaxed fetch_add",
    "io_uring versus epoll",
    "C++ templates and inlining",
    "AVX-512 licence frequency",
    "zen 4 versus Zen4 SMT",
    "optimisation of vectorised loops",
    "tlb",
    "the of and",
    "what is a reorder buffer and how big is it on modern cores",
    "seven fields a number needs before it can be quoted",
    "why was this candidate rejected under rule 3",
    "misc/benchmarks/09-false-sharing/bench.c",
    "Apple M4 Pro performance cores",
    "sched_setaffinity taskset isolcpus",
    "perf stat -e cycles,instructions,cache-misses",
    "I am seeing that my multi-threaded counter benchmark stops scaling beyond four threads on a two socket "
    "machine, the IPC drops and perf c2c reports HITM events on one cache line; should I pad the structure, "
    "pin the threads, change the allocator, or use per-thread counters and how do I verify the fix with counters",
]


def tracked_files() -> list[str]:
    out = subprocess.run(["git", "-C", str(REPO), "ls-files"], capture_output=True, text=True, check=True).stdout
    return sorted(p for p in out.splitlines() if p.endswith(SUFFIXES) and "/experiments/" not in p)


def classify(path: str) -> str:
    if path.startswith("misc/notes/"):
        return "pdf"
    if "/results/" in path and path.endswith(".txt"):
        return "xlsx"
    return "html" if path.endswith(".md") else "text"


def extract(path: str, body: str, kind: str) -> Extracted:
    title = None
    segs: list[Segment] = []
    if path.endswith(".md"):
        heading, lines = None, []
        for line in body.splitlines():
            m = HEADING.match(line)
            if m:
                if "".join(lines).strip():
                    segs.append(Segment("\n".join(lines), None, heading))
                heading, lines = m.group(1).strip()[:200], []
                title = title or heading
            else:
                lines.append(line)
        if "".join(lines).strip():
            segs.append(Segment("\n".join(lines), None, heading))
    else:
        segs.append(Segment(body, None, None))
    if kind == "pdf":
        for i, s in enumerate(segs):
            s.page = i // 3 + 1
    return Extracted(kind=kind, title=title or path, segments=segs)


def meta_for(path: str) -> tuple[list[str], list[int]]:
    h = int.from_bytes(hashlib.blake2b(path.encode(), digest_size=4).digest(), "little")
    m = re.search(r"/(\d\d)-", path)
    sections = [int(m.group(1))] if m else [h % 16 + 1]
    entry_ids = [f"F.{h % 97}"] if h % 5 < 3 else []  # ids the list does not know: no "Listed as" lines
    return entry_ids, sections


def build(out: Path, replicas: int) -> Store:
    data = out / "data"
    data.mkdir(parents=True, exist_ok=True)
    db = data / "library.sqlite"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    store = Store(db)
    # what `cpu-perf serve` registers on start, so the server finds nothing to add
    corpus = load(locate(str(REPO), data_dir=None))
    store.ensure_sources(corpus.targets)
    emb = Model2VecEmbedder(DEFAULT_MODEL)
    emb.load()
    n_chunks = 0
    files = tracked_files()
    for rep in range(replicas):
        for path in files:
            body = (REPO / path).read_text(encoding="utf-8", errors="replace")
            if not body.strip():
                continue
            kind = classify(path)
            doc = extract(path, body, kind)
            chunks = chunk(doc)
            if not chunks:
                continue
            url = BASE + (f"r{rep}/" if rep else "") + path
            entry_ids, sections = meta_for(path)
            vectors = emb.encode([f"{c.heading or ''}\n{c.text}" for c in chunks])
            n_chunks += store.replace_chunks(
                url, chunks, vectors, emb.name,
                doc_url=(url + ".pdf") if kind == "pdf" else None, final_url=url, title=(doc.title or path)[:300],
                kind=kind, status="ok", http_status=200, fetched_at=1_700_000_000.0, checked_at=1_700_000_000.0,
                pages=max((c.page or 0) for c in chunks) or None, chars=doc.chars,
                entry_ids=json.dumps(entry_ids), sections=json.dumps(sections),
            )
    store.tidy()
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (out / "fixture.json").write_text(json.dumps({
        "files": len(files), "replicas": replicas, "passages": n_chunks, "library_bytes": db.stat().st_size,
        "listed_sources_registered": len(corpus.targets), "embedder": emb.name, "built_from_commit": commit,
    }, indent=1))
    print(f"fixture: {len(files)} files x {replicas} -> {n_chunks} passages, {db.stat().st_size / 1e6:.1f} MB", file=sys.stderr)
    return store, emb


def base_queries() -> list[str]:
    spec = importlib.util.spec_from_file_location("eval_queries", MCP / "tests" / "eval_queries.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    qs: list[str] = []
    for value in vars(mod).values():
        if isinstance(value, list) and value and isinstance(value[0], tuple) and isinstance(value[0][0], str):
            qs += [t[0] for t in value]
    return list(dict.fromkeys(qs + EXTRA_QUERIES))


def constants() -> dict:
    return {
        "normaliser_version": tx.NORMALISER_VERSION,
        "stopwords": sorted(tx.STOPWORDS),
        "ise_except": sorted(tx.ISE_EXCEPT),
        "word_map": tx.WORD_MAP,
        "stem_suffixes": tx.STEM_SUFFIXES,
        "synonym_groups": [list(g) for g in tx.SYNONYM_GROUPS],
    }


def passages_json(passages, meta) -> dict:
    return {
        "passages": [
            {"id": p.chunk_id, "score": p.score, "signals": p.signals, "cite_url": p.cite_url, "title": p.title,
             "page": p.page, "heading": p.heading, "text_sha": hashlib.sha256(p.text.encode()).hexdigest()[:16]}
            for p in passages
        ],
        "meta": {k: meta.get(k) for k in ("keyword", "semantic", "below_floor", "dropped_terms", "unfetched")},
    }


class stable_ties:
    """Order equal similarities by passage id while active.

    The retriever picks its semantic candidates with numpy.argpartition and an
    unstable argsort, so which of several passages with identical vectors
    (repeated boilerplate) comes first is an accident of NumPy's selection
    algorithm. This makes that order well defined, so a second implementation
    can be compared exactly."""

    def __enter__(self):
        import numpy as np

        self.np, self.saved = np, (np.argpartition, np.argsort)
        np.argpartition = lambda a, kth, *args, **kw: self.saved[1](a, kind="stable")
        np.argsort = lambda a, *args, **kw: self.saved[1](a, kind="stable")

    def __exit__(self, *exc):
        self.np.argpartition, self.np.argsort = self.saved


def golden(store: Store, emb, queries: list[str]) -> dict:
    out: dict = {"embedder": emb.name, "cases": [], "plans": [], "embeddings": []}
    section_cycle = [9, 2, 13, 6, 4]
    for mode, getter in (("keyword", lambda: None), ("semantic", lambda: emb)):
        r = Retriever(store, getter)
        for qi, q in enumerate(queries):
            def run(name: str, **opts):
                passages, meta = r.search(q, **opts)
                wire = {k: (sorted(v) if isinstance(v, set) else v) for k, v in opts.items()}
                out["cases"].append({"mode": mode, "query": q, "variant": name, "opts": wire, **passages_json(passages, meta)})
                return passages

            first = run("default", limit=8)
            run("lookup", limit=10)
            run("section", limit=10, sections={section_cycle[qi % len(section_cycle)]})
            run("listed_only", limit=6, listed_only=True)
            if first:
                run("one_source", limit=6, per_source=6, source_url=first[0].source_url + "#frag")
                urls = [p.source_url for p in first]
                prefer = urls[1:3] + ["https://fixture.invalid/not-in-the-library"]
                boost = urls[2 % len(urls)].replace("https://", "http://www.") + "/"
                run("prefer_boost", limit=8, prefer_urls=prefer, boost_urls={boost})
    r = Retriever(store, lambda: None)
    for q in queries:
        p = r.plan(q)
        out["plans"].append({
            "query": q, "primary": p.primary, "expansions": [list(e) for e in p.expansions], "stems": p.stems,
            "identifiers": p.identifiers, "dropped": p.dropped,
            "concepts": [[list(a) for a in c] for c in p.concepts], "domain": [[list(a) for a in c] for c in p.domain],
        })
        out["embeddings"].append({"query": q, "vector": [float(x) for x in emb.encode([q])[0]]})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--replicas", type=int, default=1, help="copies of the corpus under distinct URLs (scale test; synthetic)")
    ap.add_argument("--no-golden", action="store_true")
    ap.add_argument("--existing", action="store_true", help="OUT/data/library.sqlite is already there: write only the questions and reference answers")
    ap.add_argument("--constants", action="store_true", help="rewrite src/constants.json from cpu_perf.text")
    args = ap.parse_args()
    out = Path(args.out)
    t0 = time.time()
    if args.existing:  # reference answers for a library that already exists (a copy: opening it may migrate it)
        store, emb = Store(out / "data" / "library.sqlite"), Model2VecEmbedder(DEFAULT_MODEL)
    else:
        store, emb = build(out, args.replicas)
    queries = base_queries()
    (out / "queries.json").write_text(json.dumps(queries, indent=1))
    if args.constants:
        (HERE.parent / "src" / "constants.json").write_text(json.dumps(constants(), indent=1, sort_keys=True) + "\n")
    if not args.no_golden:
        g = golden(store, emb, queries)
        (out / "golden.json").write_text(json.dumps(g))
        with stable_ties():
            (out / "golden-stable-ties.json").write_text(json.dumps(golden(store, emb, queries)))
        print(f"golden: {len(g['cases'])} cases over {len(queries)} queries", file=sys.stderr)
    store.tidy()
    store.close()
    print(f"done in {time.time() - t0:.1f}s", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
