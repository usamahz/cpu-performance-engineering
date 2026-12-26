"""Shared patched-Python server versus shared Rust daemon: memory, latency,
throughput and answer parity with 1, 5 and 20 MCP clients.

    python scripts/bench.py --fixture DIR --model MODEL_DIR --bin TARGET/release --out results.json

Each run starts one server on a private copy of the fixture library, records
memory idle, after the first (cold) search and once semantic search is ready,
asks every base question once over MCP (answer parity), then drives the same
closed-loop load generator at each client count with a varied and a repeated
workload while sampling the server's memory and CPU. Servers alternate order
between runs. Standard library only; macOS (libproc) and Linux (/proc).

Memory: on Linux the server tree's PSS. macOS has no PSS; there the kernel's
physical footprint (what Activity Monitor calls Memory: dirty and compressed
pages, not clean file-backed ones) is recorded, with resident size beside it.
The load generator's memory is recorded separately and never added.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import re
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
MCP = HERE.parents[2]
REPO = MCP.parents[1]
MIB = 1024 * 1024
DARWIN = sys.platform == "darwin"

# ----- process accounting ------------------------------------------------------------


class RUsageV4(ctypes.Structure):
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64)
        for name in (
            "user_time system_time pkg_idle_wkups interrupt_wkups pageins wired_size resident_size phys_footprint "
            "proc_start_abstime proc_exit_abstime child_user_time child_system_time child_pkg_idle_wkups "
            "child_interrupt_wkups child_pageins child_elapsed_abstime diskio_bytesread diskio_byteswritten "
            "qos_default qos_maintenance qos_background qos_utility qos_legacy qos_user_initiated qos_user_interactive "
            "billed_system_time serviced_system_time logical_writes lifetime_max_phys_footprint instructions cycles "
            "billed_energy serviced_energy interval_max_phys_footprint runnable_time"
        ).split()
    ]


if DARWIN:
    _libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    _libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")

    class _Timebase(ctypes.Structure):
        _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]

    _tb = _Timebase()
    _libc.mach_timebase_info(ctypes.byref(_tb))
    TICK_NS = _tb.numer / _tb.denom


def children(pid: int) -> list[int]:
    out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
    kids = [int(x) for x in out]
    return kids + [g for k in kids for g in children(k)]


def sample(pids: list[int]) -> dict:
    """Memory (bytes) and CPU seconds summed over the given processes."""
    total = {"footprint": 0, "rss": 0, "peak_footprint": 0, "cpu_s": 0.0, "instructions": 0, "cycles": 0}
    for pid in pids:
        if DARWIN:
            ru = RUsageV4()
            if _libproc.proc_pid_rusage(pid, 4, ctypes.byref(ru)) != 0:
                continue
            total["footprint"] += ru.phys_footprint
            total["rss"] += ru.resident_size
            total["peak_footprint"] += ru.lifetime_max_phys_footprint
            total["cpu_s"] += (ru.user_time + ru.system_time) * TICK_NS / 1e9
            total["instructions"] += ru.instructions
            total["cycles"] += ru.cycles
        else:
            try:
                smaps = Path(f"/proc/{pid}/smaps_rollup").read_text()
                stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            except OSError:
                continue
            kb = {m.group(1): int(m.group(2)) for m in re.finditer(r"^(\w+):\s+(\d+) kB", smaps, re.M)}
            total["footprint"] += (kb.get("Pss", 0) + kb.get("SwapPss", 0)) * 1024
            total["rss"] += kb.get("Rss", 0) * 1024
            total["cpu_s"] += (int(stat[11]) + int(stat[12])) / os.sysconf("SC_CLK_TCK")
    return total


def mib(n: float) -> float:
    return round(n / MIB, 2)


class Sampler(threading.Thread):
    """Peak memory of a process tree while a load phase runs."""

    def __init__(self, pids: list[int], every: float = 0.1):
        super().__init__(daemon=True)
        self.pids, self.every = pids, every
        self.peak = {"footprint": 0, "rss": 0}
        self._halt = threading.Event()

    def run(self) -> None:
        while not self._halt.is_set():
            s = sample(self.pids)
            self.peak["footprint"] = max(self.peak["footprint"], s["footprint"])
            self.peak["rss"] = max(self.peak["rss"], s["rss"])
            self._halt.wait(self.every)

    def stop(self) -> dict:
        self._halt.set()
        self.join()
        return self.peak


# ----- servers ---------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http_json(url: str, body: dict | None = None, timeout: float = 30.0):
    req = urllib.request.Request(url)
    if body is not None:
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), method="POST",
            headers={"content-type": "application/json", "accept": "application/json, text/event-stream"},
        )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode()
    if text.lstrip().startswith(("event:", "data:")):
        text = [ln[5:] for ln in text.splitlines() if ln.startswith("data:")][-1]
    return json.loads(text) if text.strip() else None


def lookup(url: str, query: str, limit: int = 10) -> str:
    out = http_json(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "lookup", "arguments": {"query": query, "scope": "sources", "limit": limit}}})
    return out["result"]["content"][0]["text"]


class Server:
    def __init__(self, kind: str, args, workdir: Path):
        self.kind = kind
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        data = workdir / f"{kind}-data"
        shutil.copytree(Path(args.fixture) / "data", data)
        self.log = open(workdir / f"{kind}.log", "w")
        env = dict(os.environ)
        if kind == "python":
            env.update(PYTHONPATH=str(MCP / "src"), HF_HUB_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1")
            for k in [k for k in env if k.startswith("CPU_PERF_")]:
                del env[k]
            env.update(dict(pair.split("=", 1) for pair in args.python_env.split(",") if pair))
            cmd = [args.python, "-m", "cpu_perf", "serve", "--transport", "http", "--host", "127.0.0.1", "--port", str(self.port),
                   "--data-dir", str(data), "--repo", str(REPO), "--no-auto-index", "--no-live-fetch", "--no-auto-update"]
        else:
            cmd = [str(Path(args.bin) / "cpu-perf-search-poc"), "serve", "--db", str(data / "library.sqlite"),
                   "--model", args.model, "--port", str(self.port), "--workers", str(args.rust_workers)] + args.rust_flags.split()
        self.t0 = time.perf_counter()
        self.proc = subprocess.Popen(cmd, env=env, stdout=self.log, stderr=subprocess.STDOUT, cwd=str(workdir))
        self.health = f"http://127.0.0.1:{self.port}/healthz"
        deadline = time.time() + 120
        while True:
            try:
                http_json(self.health, timeout=2)
                break
            except Exception:
                if self.proc.poll() is not None or time.time() > deadline:
                    raise RuntimeError(f"{kind} server did not start; see {workdir}/{kind}.log")
                time.sleep(0.05)
        self.startup_s = time.perf_counter() - self.t0

    def pids(self) -> list[int]:
        return [self.proc.pid] + children(self.proc.pid)

    def memory(self) -> dict:
        s = sample(self.pids())
        return {"footprint_mib": mib(s["footprint"]), "rss_mib": mib(s["rss"]), "peak_footprint_mib": mib(s["peak_footprint"])}

    def semantic(self) -> bool:
        return "semantic + keyword" in lookup(self.url, "tlb misses and huge pages", 3)

    def stop(self) -> None:
        self.proc.send_signal(signal.SIGINT)
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.log.close()


def settle(server: Server, seconds: float) -> dict:
    time.sleep(seconds)
    return server.memory()


def run_load(args, server: Server, workload: str, clients: int, out: Path) -> dict:
    cmd = [str(Path(args.bin) / "loadgen"), "--url", server.url, "--clients", str(clients), "--duration", str(args.duration),
           "--warmup", str(args.warmup), "--workload", workload, "--queries", str(Path(args.fixture) / "queries.json"), "--out", str(out)]
    pids = server.pids()
    before = sample(pids)
    gen = subprocess.Popen(cmd)
    watch, gen_watch = Sampler(pids), Sampler([gen.pid])
    watch.start()
    gen_watch.start()
    t0 = time.perf_counter()
    code = gen.wait()
    wall = time.perf_counter() - t0
    peak, gen_peak = watch.stop(), gen_watch.stop()
    after = sample(pids)
    if code != 0:
        raise RuntimeError(f"loadgen failed ({code}) for {server.kind} {workload} x{clients}")
    result = json.loads(out.read_text())
    cpu = after["cpu_s"] - before["cpu_s"]
    total_requests = max(1, round(result["throughput_rps"] * wall))  # warm-up included, for per-request CPU
    result.update({
        "server_peak_footprint_mib": mib(peak["footprint"]), "server_peak_rss_mib": mib(peak["rss"]),
        "server_cpu_s": round(cpu, 3), "server_cpu_cores": round(cpu / wall, 2),
        "server_cpu_ms_per_request": round(cpu * 1000 / total_requests, 4),
        "loadgen_peak_footprint_mib": mib(gen_peak["footprint"]), "loadgen_peak_rss_mib": mib(gen_peak["rss"]),
    })
    return result


def one_server(kind: str, args, workdir: Path) -> dict:
    server = Server(kind, args, workdir)
    try:
        rec: dict = {"server": kind, "startup_s": round(server.startup_s, 3)}
        rec["idle"] = settle(server, args.settle)
        t0 = time.perf_counter()
        first = lookup(server.url, "store forwarding stall", 10)
        rec["cold_first_search_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        rec["cold_first_search_semantic"] = "semantic + keyword" in first
        while not server.semantic():
            if time.perf_counter() - t0 > 120:
                raise RuntimeError(f"{kind}: semantic search never became ready")
            time.sleep(0.02)
        rec["semantic_ready_after_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        rec["warm"] = settle(server, args.settle)
        answers = workdir / f"{kind}-answers.json"
        subprocess.run([str(Path(args.bin) / "loadgen"), "--url", server.url, "--queries", str(Path(args.fixture) / "queries.json"),
                        "--dump", str(answers)], check=True)
        rec["answers"] = {a["query"]: [int(x) for x in re.findall(r"\(passage (\d+)", a["text"])] for a in json.loads(answers.read_text())}
        rec["load"] = []
        for workload in ("varied", "repeated"):
            for clients in args.clients:
                r = run_load(args, server, workload, clients, workdir / f"{kind}-{workload}-{clients}.json")
                rec["load"].append(r)
                lat = r["latency_ms"]
                print(f"  {kind:6} {workload:8} x{clients:<2} {r['throughput_rps']:>9.1f} rps  p50 {lat['p50']:.2f}  p99 {lat['p99']:.2f} ms  "
                      f"errors {r['errors']}  peak {r['server_peak_footprint_mib']:.1f} MiB", flush=True)
        rec["after_load"] = settle(server, args.settle)
        return rec
    finally:
        server.stop()


def host() -> dict:
    info = {"platform": platform.platform(), "machine": platform.machine(), "python": platform.python_version(), "cpus": os.cpu_count()}
    if DARWIN:
        for key, name in (("machdep.cpu.brand_string", "cpu"), ("hw.memsize", "ram_bytes"), ("hw.perflevel0.physicalcpu", "performance_cores"),
                          ("hw.perflevel1.physicalcpu", "efficiency_cores")):
            out = subprocess.run(["sysctl", "-n", key], capture_output=True, text=True).stdout.strip()
            if out:
                info[name] = int(out) if out.isdigit() else out
    info["memory_metric"] = "phys_footprint (macOS has no PSS)" if DARWIN else "PSS + SwapPss"
    return info


def median(values):
    return round(statistics.median(values), 3)


def summarise(runs: list[dict]) -> dict:
    out: dict = {}
    for kind in sorted({r["server"] for r in runs}):
        mine = [r for r in runs if r["server"] == kind]
        s = {
            "runs": len(mine),
            "startup_s": median([r["startup_s"] for r in mine]),
            "cold_first_search_ms": median([r["cold_first_search_ms"] for r in mine]),
            "semantic_ready_after_ms": median([r["semantic_ready_after_ms"] for r in mine]),
            "cold_first_search_semantic": all(r["cold_first_search_semantic"] for r in mine),
        }
        for phase in ("idle", "warm", "after_load"):
            s[f"{phase}_footprint_mib"] = median([r[phase]["footprint_mib"] for r in mine])
            s[f"{phase}_rss_mib"] = median([r[phase]["rss_mib"] for r in mine])
        s["lifetime_peak_footprint_mib"] = median([r["after_load"]["peak_footprint_mib"] for r in mine])
        s["load"] = {}
        for i, first in enumerate(mine[0]["load"]):
            rows = [r["load"][i] for r in mine]
            s["load"][f"{first['workload']}/{first['clients']}"] = {
                "throughput_rps": median([x["throughput_rps"] for x in rows]),
                "p50_ms": median([x["latency_ms"]["p50"] for x in rows]),
                "p95_ms": median([x["latency_ms"]["p95"] for x in rows]),
                "p99_ms": median([x["latency_ms"]["p99"] for x in rows]),
                "max_ms": round(max(x["latency_ms"]["max"] for x in rows), 3),
                "errors": sum(x["errors"] for x in rows),
                "requests": sum(x["requests"] for x in rows),
                "server_peak_footprint_mib": median([x["server_peak_footprint_mib"] for x in rows]),
                "server_peak_rss_mib": median([x["server_peak_rss_mib"] for x in rows]),
                "server_cpu_cores": median([x["server_cpu_cores"] for x in rows]),
                "server_cpu_ms_per_request": median([x["server_cpu_ms_per_request"] for x in rows]),
                "loadgen_peak_footprint_mib": median([x["loadgen_peak_footprint_mib"] for x in rows]),
                "mean_answer_bytes": median([x["mean_answer_bytes"] for x in rows]),
            }
        out[kind] = s
    return out


def answer_parity(runs: list[dict]) -> dict:
    py = next((r for r in runs if r["server"] == "python"), None)
    rs = next((r for r in runs if r["server"] == "rust"), None)
    if not py or not rs:
        return {}
    same = [q for q in py["answers"] if py["answers"][q] == rs["answers"].get(q)]
    same_set = [q for q in py["answers"] if sorted(py["answers"][q]) == sorted(rs["answers"].get(q, []))]
    top1 = [q for q in py["answers"] if py["answers"][q][:1] == rs["answers"].get(q, [])[:1]]
    differing = [q for q in py["answers"] if q not in same]
    return {"queries": len(py["answers"]), "identical_order": len(same), "same_passages_any_order": len(same_set),
            "same_first_passage": len(top1), "differing": differing}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture", required=True, help="directory written by build_fixture.py")
    ap.add_argument("--model", required=True, help="local directory of minishlab/potion-base-8M")
    ap.add_argument("--bin", required=True, help="directory holding cpu-perf-search-poc and loadgen")
    ap.add_argument("--python", default=sys.executable, help="interpreter with cpu-perf's dependencies")
    ap.add_argument("--out", required=True)
    ap.add_argument("--servers", default="python,rust")
    ap.add_argument("--clients", default="1,5,20", type=lambda s: [int(x) for x in s.split(",")])
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--duration", type=float, default=10.0)
    ap.add_argument("--warmup", type=float, default=2.0)
    ap.add_argument("--settle", type=float, default=3.0)
    ap.add_argument("--rust-workers", type=int, default=8)
    ap.add_argument("--python-env", default="", help="extra environment for the Python server, e.g. CPU_PERF_WORKER_THREADS=1")
    ap.add_argument("--rust-flags", default="", help="extra flags for the Rust daemon, e.g. --map-model")
    args = ap.parse_args()
    servers = args.servers.split(",")
    runs: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="shared-search-") as tmp:
        for n in range(args.runs):
            order = servers if n % 2 == 0 else servers[::-1]
            for kind in order:
                print(f"run {n + 1}/{args.runs}: {kind}", flush=True)
                work = Path(tmp) / f"run{n}"
                work.mkdir(exist_ok=True)
                rec = one_server(kind, args, work)
                rec["run"] = n + 1
                runs.append(rec)
                time.sleep(2)
    parity = answer_parity(runs)
    for r in runs:
        r.pop("answers", None)
    result = {
        "host": host(), "settings": {k: v for k, v in vars(args).items() if k in ("clients", "runs", "duration", "warmup", "settle", "rust_workers", "rust_flags", "python_env")},
        "fixture": json.loads((Path(args.fixture) / "fixture.json").read_text()) if (Path(args.fixture) / "fixture.json").exists() else None,
        "summary": summarise(runs), "mcp_answer_parity": parity, "runs": runs,
    }
    Path(args.out).write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps({k: {m: v[m] for m in v if m != "load"} for k, v in result["summary"].items()}, indent=1))
    print("MCP answer parity:", {k: v for k, v in parity.items() if k != "differing"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
