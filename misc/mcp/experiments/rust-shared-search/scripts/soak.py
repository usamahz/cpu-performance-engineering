"""Hold a shared server under steady load and record its memory over time.

    python scripts/soak.py --fixture DIR --bin TARGET/release --minutes 10 --out soak.json \
        [--python-env CPU_PERF_SEARCH_DAEMON=...,CPU_PERF_SEARCH_DAEMON_EMBED=1]

Five clients send new queries back to back for the whole period (the same
load generator as bench.py). Memory of the server and any helper it started
is sampled every 20 seconds. A leak shows as growth that does not level off.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench import Server, host, mib, sample  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture", required=True)
    ap.add_argument("--bin", required=True)
    ap.add_argument("--model", default="")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--python-env", default="")
    ap.add_argument("--rust-flags", default="")
    ap.add_argument("--rust-workers", type=int, default=8)
    ap.add_argument("--server", default="python")
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--clients", type=int, default=5)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="soak-") as tmp:
        server = Server(args.server, args, Path(tmp))
        try:
            result = Path(tmp) / "load.json"
            gen = subprocess.Popen([
                str(Path(args.bin) / "loadgen"), "--url", server.url, "--clients", str(args.clients), "--duration", str(args.minutes * 60),
                "--warmup", "5", "--workload", "varied", "--queries", str(Path(args.fixture) / "queries.json"), "--out", str(result)])
            series = []
            t0 = time.time()
            while gen.poll() is None:
                s = sample(server.pids())
                series.append({"t_s": round(time.time() - t0), "footprint_mib": mib(s["footprint"]), "rss_mib": mib(s["rss"]), "cpu_s": round(s["cpu_s"], 1), "processes": len(server.pids())})
                print(series[-1], flush=True)
                time.sleep(20)
            load = json.loads(result.read_text())
        finally:
            server.stop()
    Path(args.out).write_text(json.dumps({"host": host(), "minutes": args.minutes, "clients": args.clients, "python_env": args.python_env, "load": load, "memory": series}, indent=1) + "\n")
    lat = load["latency_ms"]
    print(f"{load['requests']} requests, {load['errors']} errors, {load['throughput_rps']} req/s, p50 {lat['p50']:.2f} p99 {lat['p99']:.2f} max {lat['max']:.1f} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
