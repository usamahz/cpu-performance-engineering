"""Compare the Rust engine's answers (`cpu-perf-search-poc dump`) with the
Python retriever's (`build_fixture.py` golden.json), case by case.

    python scripts/check_parity.py golden.json rust.json [--out parity.json]

A case passes when the passage ids are the same in the same order, every
score is within SCORE_TOL, and signals, citation, title, page, heading, text
and the counters in `meta` are equal. Exit status 1 if any case, plan or
passage's index form differs.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from collections import Counter, defaultdict

SCORE_TOL = 0.0015  # scores are reported to 3 decimals; allow one rounding step


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def compare_case(g: dict, r: dict) -> list[str]:
    problems = []
    gid = [p["id"] for p in g["passages"]]
    rid = [p["id"] for p in r["passages"]]
    if gid != rid:
        problems.append("order" if sorted(gid) == sorted(rid) else "ids")
        return problems
    for gp, rp in zip(g["passages"], r["passages"]):
        if abs(gp["score"] - rp["score"]) > SCORE_TOL:
            problems.append("score")
        if gp["signals"] != rp["signals"]:
            problems.append("signals")
        for key in ("cite_url", "title", "page", "heading"):
            if gp[key] != rp[key]:
                problems.append(key)
        if gp["text_sha"] != sha(rp["text"]):
            problems.append("text")
    for key in ("keyword", "semantic", "below_floor", "dropped_terms", "unfetched"):
        if g["meta"][key] != r["meta"][key]:
            problems.append(f"meta.{key}")
    return sorted(set(problems))


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    out_path = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else None
    golden = json.load(open(args[0]))
    rust = json.load(open(args[1]))
    assert len(golden["cases"]) == len(rust["cases"]), "case counts differ"

    by_group: dict = defaultdict(lambda: {"cases": 0, "identical": 0, "problems": Counter()})
    failures = []
    max_score_diff = 0.0
    top1 = top3 = with_results = 0
    for g, r in zip(golden["cases"], rust["cases"]):
        assert (g["query"], g["variant"], g["mode"]) == (r["query"], r["variant"], r["mode"])
        problems = compare_case(g, r)
        group = by_group[f"{g['mode']}/{g['variant']}"]
        group["cases"] += 1
        group["identical"] += not problems
        group["problems"].update(problems)
        if g["passages"]:
            with_results += 1
            gid, rid = [p["id"] for p in g["passages"]], [p["id"] for p in r["passages"]]
            top1 += gid[:1] == rid[:1]
            top3 += gid[:3] == rid[:3]
        for gp, rp in zip(g["passages"], r["passages"]):
            if gp["id"] == rp["id"]:
                max_score_diff = max(max_score_diff, abs(gp["score"] - rp["score"]))
        if problems:
            failures.append({
                "mode": g["mode"], "variant": g["variant"], "query": g["query"], "problems": problems,
                "python_ids": [p["id"] for p in g["passages"]], "rust_ids": [p["id"] for p in r["passages"]],
            })

    plan_diffs = []
    for gp, rp in zip(golden["plans"], rust["plans"]):
        keys = [k for k in ("primary", "expansions", "stems", "identifiers", "dropped", "concepts", "domain") if gp[k] != rp[k]]
        if keys:
            plan_diffs.append({"query": gp["query"], "fields": keys})

    emb = {"queries": 0, "max_abs_diff": 0.0, "min_cosine": 1.0}
    for ge, re_ in zip(golden["embeddings"], rust.get("embeddings", [])):
        a, b = ge["vector"], re_["vector"]
        emb["queries"] += 1
        emb["max_abs_diff"] = max(emb["max_abs_diff"], max(abs(x - y) for x, y in zip(a, b)))
        na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
        if na and nb:
            emb["min_cosine"] = min(emb["min_cosine"], sum(x * y for x, y in zip(a, b)) / (na * nb))

    total = len(golden["cases"])
    identical = total - len(failures)
    report = {
        "cases": total, "identical": identical, "differing": len(failures),
        "top1_same": top1, "top3_same": top3, "cases_with_results": with_results,
        "max_score_diff_on_matching_ids": round(max_score_diff, 6), "score_tolerance": SCORE_TOL,
        "by_group": {k: {"cases": v["cases"], "identical": v["identical"], "problems": dict(v["problems"])} for k, v in sorted(by_group.items())},
        "plans": {"queries": len(golden["plans"]), "differing": len(plan_diffs), "examples": plan_diffs[:5]},
        "embeddings": emb,
        "index_form": rust.get("index_form"),
        "failures": failures[:40],
    }
    text = json.dumps(report, indent=1)
    if out_path:
        open(out_path, "w").write(text + "\n")
    summary = {k: report[k] for k in ("cases", "identical", "differing", "top1_same", "top3_same", "cases_with_results", "max_score_diff_on_matching_ids")}
    print(json.dumps({**summary, "plans_differing": len(plan_diffs), "embeddings": emb, "index_form": report["index_form"]}, indent=1))
    for name, v in report["by_group"].items():
        if v["identical"] != v["cases"]:
            print(f"  {name}: {v['identical']}/{v['cases']} identical; {v['problems']}")
    bad_index = (report["index_form"] or {}).get("mismatches", 0)
    return 1 if failures or plan_diffs or bad_index else 0


if __name__ == "__main__":
    raise SystemExit(main())
