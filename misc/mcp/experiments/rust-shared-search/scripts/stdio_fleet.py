"""What N separate stdio servers cost, next to one shared HTTP server.

    python scripts/stdio_fleet.py --fixture DIR --out fleet.json [--counts 1,5,20]

Starts N `cpu-perf serve` processes over stdio, the way N MCP clients each
launching their own would, all on one copy of the fixture library. Records
the summed memory once they are idle, then sends each one search, waits until
every process answers semantically, and records it again. Then does the same
for one HTTP server that all N would share.

Memory is summed physical footprint on macOS (pages shared between the
processes, such as the interpreter's code, are clean and not counted) and
summed PSS on Linux.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench import MCP, REPO, free_port, host, http_json, lookup, mib, sample  # noqa: E402

QUERY = "store forwarding stall"


def serve_cmd(python: str, data: Path, extra: list[str]) -> list[str]:
    return [python, "-m", "cpu_perf", "serve", "--data-dir", str(data), "--repo", str(REPO),
            "--no-auto-index", "--no-live-fetch", "--no-auto-update", *extra]


def environment() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CPU_PERF_")}
    env.update(PYTHONPATH=str(MCP / "src"), HF_HUB_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1")
    return env


class Stdio:
    def __init__(self, python: str, data: Path, log):
        self.proc = subprocess.Popen(serve_cmd(python, data, []), env=environment(), stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=log, text=True, bufsize=1)
        self.n = 0

    def request(self, method: str, params: dict) -> dict:
        self.n += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("stdio server closed its output")
            msg = json.loads(line)
            if msg.get("id") == self.n:
                return msg

    def handshake(self) -> None:
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fleet", "version": "0"}})
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.proc.stdin.flush()

    def search(self) -> str:
        out = self.request("tools/call", {"name": "lookup", "arguments": {"query": QUERY, "scope": "sources", "limit": 5}})
        return out["result"]["content"][0]["text"]

    def stop(self) -> None:
        self.proc.stdin.close()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def memory(pids: list[int]) -> dict:
    s = sample(pids)
    return {"footprint_mib": mib(s["footprint"]), "rss_mib": mib(s["rss"])}


def fleet(n: int, args, work: Path) -> dict:
    data = work / f"stdio-{n}"
    shutil.copytree(Path(args.fixture) / "data", data)
    log = open(work / f"stdio-{n}.log", "w")
    servers = [Stdio(args.python, data, log) for _ in range(n)]
    try:
        for s in servers:
            s.handshake()
        pids = [s.proc.pid for s in servers]
        time.sleep(args.settle)
        idle = memory(pids)
        deadline = time.time() + 120
        while not all("semantic + keyword" in s.search() for s in servers):
            if time.time() > deadline:
                raise RuntimeError("semantic search never became ready")
            time.sleep(0.1)
        time.sleep(args.settle)
        return {"processes": n, "idle": idle, "warm": memory(pids)}
    finally:
        for s in servers:
            s.stop()
        log.close()


def shared(n: int, args, work: Path) -> dict:
    data = work / f"http-{n}"
    shutil.copytree(Path(args.fixture) / "data", data)
    port = free_port()
    log = open(work / f"http-{n}.log", "w")
    proc = subprocess.Popen(serve_cmd(args.python, data, ["--transport", "http", "--port", str(port)]), env=environment(), stdout=log, stderr=log)
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        deadline = time.time() + 120
        while True:
            try:
                http_json(f"http://127.0.0.1:{port}/healthz", timeout=2)
                break
            except Exception:
                if time.time() > deadline:
                    raise
                time.sleep(0.05)
        time.sleep(args.settle)
        idle = memory([proc.pid])
        while not all("semantic + keyword" in lookup(url, QUERY, 5) for _ in range(n)):  # one search per client
            time.sleep(0.1)
        time.sleep(args.settle)
        return {"clients": n, "idle": idle, "warm": memory([proc.pid])}
    finally:
        proc.send_signal(2)
        proc.wait(10)
        log.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture", required=True)
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--out", required=True)
    ap.add_argument("--counts", default="1,5,20", type=lambda s: [int(x) for x in s.split(",")])
    ap.add_argument("--settle", type=float, default=4.0)
    args = ap.parse_args()
    rows = []
    with tempfile.TemporaryDirectory(prefix="stdio-fleet-") as tmp:
        for n in args.counts:
            row = {"clients": n, "separate_stdio": fleet(n, args, Path(tmp)), "shared_http": shared(n, args, Path(tmp))}
            rows.append(row)
            a, b = row["separate_stdio"], row["shared_http"]
            print(f"{n:2} clients: separate {a['idle']['footprint_mib']:8.1f} idle {a['warm']['footprint_mib']:8.1f} warm MiB | "
                  f"shared {b['idle']['footprint_mib']:6.1f} idle {b['warm']['footprint_mib']:6.1f} warm MiB", flush=True)
    Path(args.out).write_text(json.dumps({"host": host(), "rows": rows}, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
