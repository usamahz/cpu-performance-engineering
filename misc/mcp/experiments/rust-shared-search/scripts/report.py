"""Markdown tables from a bench.py result file (medians across runs).

    python scripts/report.py results/shared-search-results.json
"""

from __future__ import annotations

import json
import sys


def ratio(a: float, b: float) -> str:
    return f"{a / b:.1f}x" if b else "n/a"


def main() -> int:
    r = json.load(open(sys.argv[1]))
    s = r["summary"]
    py, rs = s["python"], s["rust"]
    runs = r["runs"]

    def spread(kind: str, phase: str) -> str:
        vals = [x[phase]["footprint_mib"] for x in runs if x["server"] == kind]
        return f"{min(vals):.1f}-{max(vals):.1f}"

    print(f"Medians of {py['runs']} runs per server; {r['host'].get('cpu', r['host']['machine'])}; memory = {r['host']['memory_metric']}.\n")
    print("| Server state (one shared process) | Python MiB | range | Rust MiB | range | Python / Rust |")
    print("|---|---:|---:|---:|---:|---:|")
    for label, phase in (("Idle, before any search", "idle"), ("Model loaded, after first searches", "warm"), ("After all load phases", "after_load")):
        a, b = py[f"{phase}_footprint_mib"], rs[f"{phase}_footprint_mib"]
        print(f"| {label} | {a:.1f} | {spread('python', phase)} | {b:.1f} | {spread('rust', phase)} | {ratio(a, b)} |")
    a, b = py["lifetime_peak_footprint_mib"], rs["lifetime_peak_footprint_mib"]
    print(f"| Lifetime peak | {a:.1f} | | {b:.1f} | | {ratio(a, b)} |")
    print()
    print("| Resident size (MiB) | Python | Rust |")
    print("|---|---:|---:|")
    for label, phase in (("Idle", "idle"), ("Model loaded", "warm"), ("After load", "after_load")):
        print(f"| {label} | {py[f'{phase}_rss_mib']:.1f} | {rs[f'{phase}_rss_mib']:.1f} |")
    print()
    print("| Start and first search | Python | Rust |")
    print("|---|---:|---:|")
    print(f"| Process start to /healthz (s) | {py['startup_s']:.2f} | {rs['startup_s']:.2f} |")
    print(f"| First search (ms) | {py['cold_first_search_ms']:.1f} | {rs['cold_first_search_ms']:.1f} |")
    print(f"| First search used the model | {'yes' if py['cold_first_search_semantic'] else 'no (keyword answer)'} | {'yes' if rs['cold_first_search_semantic'] else 'no'} |")
    print(f"| Semantic answers from (ms after first search) | {py['semantic_ready_after_ms']:.0f} | {rs['semantic_ready_after_ms']:.0f} |")
    print()
    for workload, title in (("varied", "Varied queries (almost every query new to the server)"), ("repeated", "Repeated queries (8 questions, served from the result cache)")):
        print(f"**{title}**\n")
        print("| Clients | Server | req/s | p50 ms | p95 ms | p99 ms | max ms | errors | peak MiB | CPU cores | CPU ms/req |")
        print("|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for key in [k for k in py["load"] if k.startswith(workload)]:
            for name, side in (("Python", py), ("Rust", rs)):
                x = side["load"][key]
                print(f"| {key.split('/')[1]} | {name} | {x['throughput_rps']:.0f} | {x['p50_ms']:.2f} | {x['p95_ms']:.2f} | {x['p99_ms']:.2f} | "
                      f"{x['max_ms']:.1f} | {x['errors']} | {x['server_peak_footprint_mib']:.1f} | {x['server_cpu_cores']:.2f} | {x['server_cpu_ms_per_request']:.3f} |")
        print()
    gen = max(x["loadgen_peak_footprint_mib"] for side in (py, rs) for x in side["load"].values())
    print(f"Load generator peak memory (separate process, not included above): up to {gen:.1f} MiB.")
    p = r.get("mcp_answer_parity") or {}
    if p:
        print(f"\nMCP answers, first run of each server: {p['identical_order']}/{p['queries']} questions return the same passages in the same order, "
              f"{p['same_passages_any_order']}/{p['queries']} the same passages, {p['same_first_passage']}/{p['queries']} the same first passage.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
