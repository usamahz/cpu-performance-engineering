"""Compare installed cpu-perf and the POC in fresh, sequential processes.

Run with the installed package's Python, passing its site-packages directory
as --baseline. All databases are synthetic and live under --scratch.
Only the existing embedding model cache is read; model downloads are disabled.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "misc/mcp/src"
QUERY = "false sharing between cores on one cache line"


def snapshot(database):
    values = {}
    for line in Path("/proc/self/smaps_rollup").read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            values[parts[0].rstrip(":")] = int(parts[1])
    descriptors = 0
    for fd in Path("/proc/self/fd").iterdir():
        try:
            if fd.readlink() == database:
                descriptors += 1
        except OSError:
            pass
    return {
        "pss_mib": values["Pss"] / 1024,
        "rss_mib": values["Rss"] / 1024,
        "swap_pss_mib": values.get("SwapPss", 0) / 1024,
        "database_fds": descriptors,
        "threads": len(list(Path("/proc/self/task").iterdir())),
    }


def prepare(directory):
    from cpu_perf.corpus import CrawlTarget
    from cpu_perf.library.chunk import Chunk
    from cpu_perf.library.embed import get_embedder
    from cpu_perf.library.store import Store

    store = Store(directory / "library.sqlite")
    emb = get_embedder()
    assert emb is not None, "Default model must already be cached"
    texts = [
        "False sharing between cores on one cache line slows concurrent writes. Padding separates writers.",
        "Memory bandwidth limits streaming throughput. The roofline model relates bandwidth and arithmetic intensity.",
        "Tail latency requires a latency histogram and a careful load generator to avoid coordinated omission.",
        "Profiling CPU stalls with hardware performance counters helps identify the workload bottleneck.",
    ]
    for i, text in enumerate(texts):
        url = f"https://example.test/memory-poc/{i}"
        title = f"Fixture {i}"
        store.ensure_sources([CrawlTarget(url=url, entry_ids=[f"4.1.{i+1}"], sections=[4], title=title)])
        store.replace_chunks(url, [Chunk(ord=0, page=None, heading=title, text=text)],
                             emb.encode([text]), emb.name, status="indexed", title=title)
    store.close()
    return {"fixture_sources": len(texts), "model": emb.name}


def startup(directory):
    from cpu_perf.__main__ import _brain, build_parser
    from cpu_perf.brain import BrainHolder
    from cpu_perf.server import create_server

    args = build_parser().parse_args([
        "serve", "--repo", str(ROOT), "--data-dir", str(directory),
        "--no-auto-index", "--no-auto-update", "--no-live-fetch",
    ])
    brain = _brain(args, auto_index=False, live_fetch=False)
    server = create_server(BrainHolder(brain), live_fetch=False, structured=False)
    lib = brain.lib
    completed = threading.Event()
    maintain = lib.maintain

    def once():
        try:
            return maintain()
        finally:
            completed.set()

    lib.maintain = once
    lib.start()
    assert completed.wait(60), "Startup maintenance timed out"
    before = snapshot(directory / "library.sqlite")
    before["model_loaded"] = lib._embedder is not None
    started = time.monotonic()
    first_passages, first_meta = lib.retriever.search(QUERY)
    elapsed = time.monotonic() - started
    assert first_passages, "First request must retain keyword search while the model loads"
    # This explicit wait belongs to the measurement harness, not a request.
    # The revised POC starts loading asynchronously and answers cold requests
    # from the keyword index until the model is ready.
    lib.load_embedder()
    readiness_elapsed = time.monotonic() - started
    passages, meta = lib.retriever.search(QUERY)
    assert passages and meta["semantic"] > 0, "Semantic search must remain enabled"
    after = snapshot(directory / "library.sqlite")
    after["model_loaded"] = lib._embedder is not None
    signature = [(p.chunk_id, p.text, p.score, p.signals) for p in passages]
    for _ in range(3):
        repeated, metadata = lib.retriever.search(QUERY)
        assert [(p.chunk_id, p.text, p.score, p.signals) for p in repeated] == signature
    lib.stop()
    lib._thread.join(timeout=5)
    lib._pool.shutdown(wait=True)
    lib.store.close()
    return {"idle": before, "after_semantic_ready_search": after,
            "first_response_seconds": elapsed,
            "first_response_semantic_hits": first_meta["semantic"],
            "first_response_keyword_hits": first_meta["keyword"],
            "model_ready_seconds_after_first_request": readiness_elapsed,
            "search_signature": signature}


def churn(directory):
    from cpu_perf.library.store import Store

    store = Store(directory / "library.sqlite")
    con = store._conn()
    con.execute("CREATE TABLE fixture(payload BLOB)")
    con.executemany("INSERT INTO fixture VALUES(zeroblob(4096))", [()] * 1024)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    gc.collect()
    before = snapshot(store.path)
    errors = []

    def worker():
        try:
            # Scan a 4 MiB table to populate each connection's page cache.
            store._conn().execute("SELECT sum(length(hex(payload))) FROM fixture").fetchone()
        except Exception as exc:
            errors.append(repr(exc))

    # Hold cyclic collection constant: thread cleanup should not depend on it.
    gc.disable()
    try:
        batches = []
        for _ in range(2):
            for _ in range(30):
                thread = threading.Thread(target=worker)
                thread.start()
                thread.join(timeout=30)
                assert not thread.is_alive()
            assert not errors, errors
            batches.append(snapshot(store.path))
        gc.collect()
        collected = snapshot(store.path)
    finally:
        gc.enable()
        store.close()
    return {"before": before, "after_30_retired_threads": batches[0],
            "after_60_retired_threads": batches[1],
            "after_forced_gc": collected, "cyclic_gc_disabled_during_churn": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--scratch", type=Path, default=ROOT / ".poc/measurements")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--worker", choices=["prepare", "startup", "churn"])
    parser.add_argument("--data", type=Path)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(globals()[args.worker](args.data.resolve())))
        return
    assert args.baseline and args.output and args.repeats > 0
    args.scratch.mkdir(parents=True, exist_ok=True)

    def run(variant, mode, directory):
        env = os.environ.copy()
        env.update(PYTHONPATH=str(args.baseline if variant == "baseline" else SOURCE),
                   HF_HUB_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1")
        return json.loads(subprocess.check_output([
            sys.executable, "-B", str(Path(__file__).resolve()), "--worker", mode,
            "--data", str(directory),
        ], env=env, text=True, timeout=120))

    result = {"python": sys.version, "platform": platform.platform(),
              "baseline": str(args.baseline), "patched_source": str(SOURCE),
              "base_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
              "runs": []}
    with tempfile.TemporaryDirectory(dir=args.scratch) as root:
        root = Path(root)
        seed = root / "seed"
        seed.mkdir()
        result["fixture"] = run("baseline", "prepare", seed)
        for i in range(args.repeats):
            for variant in (["baseline", "patched"] if i % 2 == 0 else ["patched", "baseline"]):
                case = {"repeat": i, "variant": variant}
                for mode in ["startup", "churn"]:
                    with tempfile.TemporaryDirectory(dir=root) as data:
                        data = Path(data)
                        if mode == "startup":
                            shutil.copyfile(seed / "library.sqlite", data / "library.sqlite")
                        case[mode] = run(variant, mode, data)
                result["runs"].append(case)
                print(f"{variant} repeat {i}: idle PSS {case['startup']['idle']['pss_mib']:.1f} MiB", flush=True)
    # Preserve the measurements even if a correctness assertion fails.
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    signatures = {json.dumps(r["startup"]["search_signature"]) for r in result["runs"]}
    assert len(signatures) == 1, "Search results differ between baseline and POC"
    for case in result["runs"]:
        if case["variant"] == "patched":
            assert not case["startup"]["idle"]["model_loaded"]
            assert case["startup"]["after_semantic_ready_search"]["model_loaded"]
            # SQLite may keep one reusable fd while another connection has the
            # file open, even after Connection.close(). It must not accumulate.
            churn_result = case["churn"]
            assert churn_result["after_30_retired_threads"]["database_fds"] <= churn_result["before"]["database_fds"] + 1
            assert churn_result["after_60_retired_threads"]["database_fds"] == churn_result["after_30_retired_threads"]["database_fds"]
    result["identical_search_results"] = True
    result["summary"] = {}
    for variant in ["baseline", "patched"]:
        runs = [r for r in result["runs"] if r["variant"] == variant]
        result["summary"][variant] = {
            "median_idle_pss_mib": statistics.median(r["startup"]["idle"]["pss_mib"] for r in runs),
            "median_ready_search_pss_mib": statistics.median(r["startup"]["after_semantic_ready_search"]["pss_mib"] for r in runs),
            "median_churn_pss_growth_mib": statistics.median(
                r["churn"]["after_30_retired_threads"]["pss_mib"] - r["churn"]["before"]["pss_mib"] for r in runs),
        }
    # Keep identifying the measured implementation after the patch is committed.
    changed_source = [
        "misc/mcp/src/cpu_perf/brain.py",
        "misc/mcp/src/cpu_perf/library/embed.py",
        "misc/mcp/src/cpu_perf/library/service.py",
        "misc/mcp/src/cpu_perf/library/store.py",
    ]
    result["source_sha256"] = {
        name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
        for name in changed_source
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
