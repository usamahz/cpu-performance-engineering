"""End to end: what an MCP client experiences, before and after.

    python scripts/e2e.py --fixture DIR --baseline-src DIR --out e2e.json

Drives the official MCP Python client through a scripted session of ten tool
calls (ask, lookup, search, fetch, get_entry, get_section, check_evidence,
library_status), with 1, 5 and 20 sessions starting at the same moment, against:

  original-stdio    cpu-perf 0.1.1 source, one stdio server per client
  patched-stdio     this branch, one stdio server per client
  shared-http-40    this branch, one HTTP server, 40 search threads (as before the limit)
  shared-http       this branch, one HTTP server, default search-thread limit
  shared-helper-N   the same with passage search in the Rust helper process and N search threads
  front-N           the Rust front end with N Python workers sharing its search engine

A stdio session includes launching its server, because that is what a client
configured with a command does on every start. A shared server is measured
three times: the first sessions after it starts ("cold"), a second set
("second", which pays the one-off cost of the first semantic search), and a
third ("running"), which is what a long-lived daemon serves.

Each session then repeats its ten calls with new questions ("later pass"), so
calls on an established session can be compared like for like.

Every session asks different questions (word mixes of the fixture questions,
seeded by round and session), so no answer comes from another session's cache.
Timings are taken in the client, around each call.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench import MCP, REPO, children, free_port, host, http_json, mib, sample  # noqa: E402

CONFIGS = ("original-stdio", "patched-stdio", "shared-http-40", "shared-http")
SERVE = ["--no-auto-index", "--no-live-fetch", "--no-auto-update"]


def questions(fixture: Path) -> list[list[str]]:
    return [q.split() for q in json.loads((fixture / "queries.json").read_text()) if len(q.split()) >= 2]


def make_query(rng: random.Random, base: list[list[str]]) -> str:
    words: list[str] = []
    for _ in range(2):
        q = rng.choice(base)
        take = min(len(q), rng.randint(2, 4))
        start = rng.randint(0, len(q) - take)
        words += q[start : start + take]
    return " ".join(words)


def environment(src: Path, extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CPU_PERF_")}
    env.update(PYTHONPATH=str(src), HF_HUB_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1")
    env.update(extra or {})
    return env


async def session(target, rng: random.Random, base: list[list[str]], rec: dict, done, release) -> None:
    """One client: connect, list the tools, make ten calls, then hold the connection until released."""
    calls: list[tuple[str, float, bool]] = []
    t0 = time.perf_counter()
    try:
        async with Client(target, cache=None, read_timeout_seconds=120) as c:
            rec["connect_ms"] = (time.perf_counter() - t0) * 1000
            t = time.perf_counter()
            await c.list_tools()
            rec["list_tools_ms"] = (time.perf_counter() - t) * 1000

            async def call(tool: str, args: dict, label: str | None = None):
                t = time.perf_counter()
                r = await c.call_tool(tool, args)
                calls.append((label or tool, (time.perf_counter() - t) * 1000, bool(r.is_error)))
                return r

            async def script(first_pass: bool) -> None:
                first = await call("ask", {"question": make_query(rng, base)})
                if first_pass:
                    rec["first_answer_ms"] = (time.perf_counter() - t0) * 1000
                    rec["first_answer_chars"] = len(first.content[0].text)
                passages = await call("lookup", {"query": make_query(rng, base), "scope": "sources"}, "lookup sources")
                if first_pass:
                    rec["first_lookup_semantic"] = "semantic + keyword" in passages.content[0].text
                await call("lookup", {"query": make_query(rng, base), "scope": "list"}, "lookup list")
                found = await call("search", {"query": make_query(rng, base)})
                results = (found.structured_content or {}).get("results") or []
                if results:
                    await call("fetch", {"id": results[0]["id"]})
                await call("get_entry", {"ref": "4.3.5"})
                await call("get_section", {"section": str(rng.randint(2, 15))})
                await call("check_evidence", {"claim": "2.3x faster on a 64-core server with AVX-512, " + make_query(rng, base)})
                await call("ask", {"question": make_query(rng, base), "detail": "full"}, "ask full")
                await call("library_status", {})

            await script(True)
            rec["session_ms"] = (time.perf_counter() - t0) * 1000
            rec["calls"] = list(calls)
            # the same ten calls again with new questions: what a session costs once it is under way
            calls.clear()
            t = time.perf_counter()
            await script(False)
            rec["later_pass_ms"] = (time.perf_counter() - t) * 1000
            rec["later_calls"] = list(calls)
            done()
            await release.wait()
    except BaseException as exc:  # a failed session is a result, not a crash of the harness
        inner = exc
        while isinstance(inner, BaseExceptionGroup) and inner.exceptions:  # the client reports failures in groups
            inner = inner.exceptions[0]
        rec["error"] = f"{type(inner).__name__}: {inner}"[:300]
        done()
        if not isinstance(exc, Exception):
            raise


async def run_round(targets: list, seeds: list[int], base, server_pids) -> dict:
    """All sessions at once; memory and CPU of the servers sampled while every session is still attached."""
    recs: list[dict] = [{} for _ in targets]
    release = anyio.Event()
    finished = anyio.Event()
    left = [len(targets)]

    def done() -> None:
        left[0] -= 1
        if left[0] == 0:
            finished.set()

    t0 = time.perf_counter()
    cpu0 = sample(server_pids())["cpu_s"]
    async with anyio.create_task_group() as tg:
        for target, seed, rec in zip(targets, seeds, recs):
            tg.start_soon(session, target, random.Random(seed), base, rec, done, release)
        await finished.wait()
        wall = time.perf_counter() - t0
        pids = server_pids()
        used = sample(pids)
        release.set()
    return {
        "wall_s": round(wall, 3), "server_processes": len(pids), "server_footprint_mib": mib(used["footprint"]),
        "server_rss_mib": mib(used["rss"]), "server_cpu_s": round(used["cpu_s"] - cpu0, 3), "sessions": recs,
    }


def one(config: str, n: int, args, base, work: Path, run: int) -> list[dict]:
    src = Path(args.baseline_src) if config == "original-stdio" else MCP / "src"
    data = work / f"{config}-{n}-{run}"
    shutil.copytree(Path(args.fixture) / "data", data)
    common = ["-m", "cpu_perf", "serve", "--data-dir", str(data), "--repo", str(REPO), *SERVE]
    seed = lambda rnd, i: run * 1_000_000 + rnd * 10_000 + i  # noqa: E731
    rounds = []
    if config.endswith("stdio"):
        params = StdioServerParameters(command=args.python, args=common, env=environment(src))
        me = os.getpid()
        r = anyio.run(run_round, [params] * n, [seed(0, i) for i in range(n)], base, lambda: children(me))
        rounds.append({"round": "cold", **r})
        return rounds
    port = free_port()
    extra = {}
    if config.startswith(("shared-http-", "shared-helper-")):  # shared-http-N, shared-helper-N: N search threads
        extra["CPU_PERF_WORKER_THREADS"] = config.rsplit("-", 1)[1]
    if config.startswith("shared-helper"):
        if not args.helper:
            raise SystemExit("shared-helper needs --helper (the cpu-perf-search-poc binary)")
        extra["CPU_PERF_SEARCH_DAEMON"] = args.helper
        if "-embed-" in config:  # shared-helper-embed-N: the helper also embeds the query
            extra["CPU_PERF_SEARCH_DAEMON_EMBED"] = "1"
    log = open(work / f"{config}-{n}-{run}.log", "w")
    cmd = [args.python, *common, "--transport", "http", "--port", str(port)]
    if config.startswith("front-"):  # front-N: the Rust front end with N Python workers
        if not (args.helper and args.model):
            raise SystemExit("front needs --helper (the cpu-perf-search-poc binary) and --model")
        cmd = [args.helper, "front", "--data-dir", str(data), "--model", args.model, "--port", str(port), "--python", args.python,
               "--repo", str(REPO), "--python-workers", config.rsplit("-", 1)[1], "--worker-flags", " ".join(SERVE)]
    proc = subprocess.Popen(cmd, env=environment(src, extra), stdout=log, stderr=log)
    try:
        deadline = time.time() + 120
        while True:
            try:
                http_json(f"http://127.0.0.1:{port}/healthz", timeout=2)
                break
            except Exception:
                if proc.poll() is not None or time.time() > deadline:
                    raise RuntimeError(f"{config} server did not start")
                time.sleep(0.05)
        url = f"http://127.0.0.1:{port}/mcp"
        for rnd, name in enumerate(("cold", "second", "running")):
            r = anyio.run(run_round, [url] * n, [seed(rnd, i) for i in range(n)], base, lambda: [proc.pid] + children(proc.pid))
            rounds.append({"round": name, **r})
            time.sleep(1)
    finally:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        if args.keep_failed_logs and any("error" in s for r in rounds for s in r["sessions"]):
            shutil.copy(work / f"{config}-{n}-{run}.log", Path(args.keep_failed_logs) / f"failed-{config}-{n}-{run}.log")
    return rounds


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return round(s[min(len(s) - 1, max(0, int(round(p / 100 * len(s) + 0.5)) - 1))], 2)


def summarise(rows: list[dict]) -> list[dict]:
    """One line per (config, clients, round): sessions pooled across runs, totals as medians of runs."""
    out = []
    keys = sorted({(r["config"], r["clients"], r["round"]) for r in rows}, key=lambda k: (CONFIGS.index(k[0]) if k[0] in CONFIGS else len(CONFIGS), k[0], k[1], k[2]))
    for config, clients, rnd in keys:
        mine = [r for r in rows if (r["config"], r["clients"], r["round"]) == (config, clients, rnd)]
        sessions = [s for r in mine for s in r["sessions"]]
        ok = [s for s in sessions if "session_ms" in s]
        calls = [c for s in ok for c in s["calls"]]
        later = [c for s in ok for c in s["later_calls"]]
        later_tools: dict = {}
        for label, ms, _err in later:
            later_tools.setdefault(label, []).append(ms)
        tools: dict = {}
        for label, ms, _err in calls:
            tools.setdefault(label, []).append(ms)
        out.append({
            "config": config, "clients": clients, "round": rnd, "runs": len(mine), "sessions": len(sessions),
            "failed_sessions": len(sessions) - len(ok), "tool_errors": sum(1 for c in calls + later if c[2]),
            "connect_ms_p50": pct([s["connect_ms"] for s in ok], 50), "connect_ms_p95": pct([s["connect_ms"] for s in ok], 95),
            "first_answer_ms_p50": pct([s["first_answer_ms"] for s in ok], 50), "first_answer_ms_p95": pct([s["first_answer_ms"] for s in ok], 95),
            "session_ms_p50": pct([s["session_ms"] for s in ok], 50), "session_ms_p95": pct([s["session_ms"] for s in ok], 95),
            "session_ms_max": round(max((s["session_ms"] for s in ok), default=0.0), 2),
            "call_ms_p50": pct([c[1] for c in calls], 50), "call_ms_p95": pct([c[1] for c in calls], 95), "call_ms_p99": pct([c[1] for c in calls], 99),
            "later_pass_ms_p50": pct([s["later_pass_ms"] for s in ok], 50), "later_pass_ms_p95": pct([s["later_pass_ms"] for s in ok], 95),
            "later_call_ms_p50": pct([c[1] for c in later], 50), "later_call_ms_p95": pct([c[1] for c in later], 95),
            "later_call_ms_p99": pct([c[1] for c in later], 99),
            "later_tools_ms_p50": {k: pct(v, 50) for k, v in later_tools.items()},
            "first_lookup_semantic": sum(1 for s in ok if s.get("first_lookup_semantic")),
            "all_sessions_done_s": round(statistics.median(r["wall_s"] for r in mine), 3),
            "server_cpu_s": round(statistics.median(r["server_cpu_s"] for r in mine), 3),
            "server_footprint_mib": round(statistics.median(r["server_footprint_mib"] for r in mine), 1),
            "server_processes": mine[0]["server_processes"],
            "tools_ms_p50": {k: pct(v, 50) for k, v in tools.items()}, "tools_ms_p95": {k: pct(v, 95) for k, v in tools.items()},
        })
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture", required=True)
    ap.add_argument("--baseline-src", required=True, help="src directory of cpu-perf 0.1.1 (git archive mcp-v0.1.1 misc/mcp/src)")
    ap.add_argument("--model", help="local directory of minishlab/potion-base-8M, for front configs")
    ap.add_argument("--helper", help="the built cpu-perf-search-poc binary, for shared-helper configs")
    ap.add_argument("--keep-failed-logs", help="directory to copy a shared server's log to when a session against it fails")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--out", required=True)
    ap.add_argument("--configs", default=",".join(CONFIGS))
    ap.add_argument("--clients", default="1,5,20", type=lambda s: [int(x) for x in s.split(",")])
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--raw", action="store_true", help="also record every session's timings (several MB)")
    args = ap.parse_args()
    base = questions(Path(args.fixture))
    rows: list[dict] = []
    configs = args.configs.split(",")
    with tempfile.TemporaryDirectory(prefix="e2e-") as tmp:
        for run in range(args.runs):
            for config in configs if run % 2 == 0 else configs[::-1]:
                for n in args.clients:
                    for r in one(config, n, args, base, Path(tmp), run):
                        rows.append({"config": config, "clients": n, "run": run + 1, **r})
                        ok = [s for s in r["sessions"] if "session_ms" in s]
                        mid = statistics.median(s["session_ms"] for s in ok) if ok else float("nan")
                        print(f"run {run + 1} {config:15} x{n:<2} {r['round']:4}: session p50 {mid:8.1f} ms, all done {r['wall_s']:6.2f} s, "
                              f"cpu {r['server_cpu_s']:6.2f} s, {r['server_footprint_mib']:7.1f} MiB, failed {len(r['sessions']) - len(ok)}", flush=True)
                    time.sleep(1)
    summary = summarise(rows)
    if not args.raw:  # the per-session timings are most of the file; the summary and per-run totals are what the README quotes
        for r in rows:
            sessions = r["sessions"]
            r["sessions"], r["failed_sessions"] = len(sessions), sum("session_ms" not in s for s in sessions)
    Path(args.out).write_text(json.dumps({"host": host(), "runs": args.runs, "summary": summary, "runs_detail": rows}, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
