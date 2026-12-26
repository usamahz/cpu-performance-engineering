"""The front end doing what the benchmarks leave out: crawling, a worker dying, and SIGTERM.

    python scripts/front_ops.py --front target/release/cpu-perf-search-poc --model $MODEL --out ops.json

It builds a copy of this repository whose README links point at a local web
site (one small page per link), starts the front end on an empty library with
indexing on, and checks that

- exactly one fetch reaches the site per page, although every Python worker
  runs the maintenance loop (the crawl lock at work);
- calls made through the front end while the library is being written all
  succeed, and afterwards a search finds a page crawled during the run;
- a worker killed with SIGKILL is started again and calls keep being answered;
- SIGTERM stops the front end and every worker.

The workers are confined to 127.0.0.1 by a `sitecustomize` module written for
the run, so nothing here touches the network or the installed server.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
from mcp import Client

HERE = Path(__file__).resolve().parent
MCP = HERE.parents[2]
REPO = MCP.parents[1]

LOOPBACK_ONLY = '''
from cpu_perf import net

def check_url(self, url):
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.hostname != "127.0.0.1":
        raise net.Refused("front_ops: only the local site may be fetched")
    return parts.scheme, "127.0.0.1", parts.port or 80, ["127.0.0.1"]

net.Fetcher.check_url = check_url
'''

TOPICS = ["cache line contention", "branch prediction", "memory bandwidth", "huge pages and TLB reach", "vectorised loops", "lock convoys", "tail latency"]


class Site:
    def __init__(self, pages: int):
        self.hits: dict[str, int] = {}
        self.guard = threading.Lock()
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                path = self.path.split("?")[0]
                with site.guard:
                    site.hits[path] = site.hits.get(path, 0) + 1
                m = re.fullmatch(r"/doc/(\d+)\.html", path)
                if path == "/robots.txt":
                    status, body = 200, b"User-agent: *\nAllow: /\n"
                elif m and int(m.group(1)) < pages:
                    time.sleep(0.02)
                    n = int(m.group(1))
                    paras = "".join(
                        f"<p>Document {n}, part {k}. The marker word for this page is zebra{n}quokka. It discusses {TOPICS[(n + k) % len(TOPICS)]} "
                        f"and how to measure it with hardware counters, with worked numbers for case {n * 7 + k}.</p>"
                        for k in range(6)
                    )
                    status, body = 200, f"<html><head><title>Local document {n}</title></head><body><article><h1>Local document {n}</h1>{paras}</article></body></html>".encode()
                else:
                    status, body = 404, b""
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8" if path != "/robots.txt" else "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def local_repo(work: Path) -> tuple[Path, Site]:
    """This repository's tracked files, with every README link pointing at a page of a local site."""
    repo = work / "repo"
    repo.mkdir()
    tar = subprocess.run(["git", "-C", str(REPO), "archive", "HEAD"], check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(repo)], input=tar, check=True)
    readme = (repo / "README.md").read_text()
    urls = list(dict.fromkeys(re.findall(r"\]\((https?://[^)\s]+)\)", readme)))
    site = Site(len(urls))
    for n, url in enumerate(urls):
        readme = readme.replace(f"]({url})", f"]({site.base}/doc/{n}.html)")
    (repo / "README.md").write_text(readme)
    return repo, site


def get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.loads(r.read())


def statuses(db: Path) -> dict[str, int]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        return dict(con.execute("SELECT status, count(*) FROM sources GROUP BY status").fetchall())
    except sqlite3.Error:
        return {}
    finally:
        con.close()


async def calls(url: str, stop: anyio.Event, log: list[dict], ask: bool) -> None:
    """One client making calls until told to stop; every call's outcome is recorded.

    `ask` reads a source it wants and the library does not have yet, on the
    spot and in whichever worker took the call. That is a fetch outside the
    crawl, so the crawl run leaves `ask` out (--ask puts it back) to count the
    crawl's own fetches."""
    n = 0
    async with Client(url, cache=None, read_timeout_seconds=60) as c:
        while not stop.is_set():
            n += 1
            tool, args = [("lookup", {"query": f"{TOPICS[n % len(TOPICS)]} zebra{n % 40}quokka", "scope": "sources"}), ("library_status", {}),
                          ("ask", {"question": f"how do I measure {TOPICS[n % len(TOPICS)]}?"}) if ask else ("search", {"query": f"measure {TOPICS[n % len(TOPICS)]}"}),
                          ("get_entry", {"ref": "4.3.5"})][n % 4]
            t = time.perf_counter()
            try:
                r = await c.call_tool(tool, args)
                log.append({"tool": tool, "ms": (time.perf_counter() - t) * 1000, "error": bool(r.is_error), "at": time.time()})
            except Exception as exc:
                log.append({"tool": tool, "ms": (time.perf_counter() - t) * 1000, "error": True, "what": f"{type(exc).__name__}: {exc}"[:200], "at": time.time()})
            await anyio.sleep(0.05)


async def during(url: str, clients: int, until, log: list[dict], ask: bool = True) -> None:
    stop = anyio.Event()
    async with anyio.create_task_group() as tg:
        for _ in range(clients):
            tg.start_soon(calls, url, stop, log, ask)
        await anyio.to_thread.run_sync(until)
        stop.set()


async def one_call(url: str, tool: str, args: dict) -> str:
    async with Client(url, cache=None, read_timeout_seconds=60) as c:
        r = await c.call_tool(tool, args)
        return r.content[0].text


def children(pid: int) -> list[int]:
    out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
    return [int(x) for x in out]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--front", required=True, help="the built cpu-perf-search-poc binary")
    ap.add_argument("--model", required=True)
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--ask", action="store_true", help="include ask in the calls made during the crawl (it fetches on demand)")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    result: dict = {"workers": args.workers, "checks": {}}
    checks = result["checks"]
    with tempfile.TemporaryDirectory(prefix="front-ops-") as tmp:
        work = Path(tmp)
        repo, site = local_repo(work)
        pages = len([1 for _ in re.finditer(re.escape(site.base) + r"/doc/\d+\.html", (repo / "README.md").read_text())])
        (work / "site").mkdir()
        (work / "site" / "sitecustomize.py").write_text(LOOPBACK_ONLY)
        data = work / "data"
        data.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("CPU_PERF_")}
        env.update(PYTHONPATH=f"{MCP / 'src'}{os.pathsep}{work / 'site'}", HF_HUB_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1")
        with open(work / "front.log", "w") as log_file:
            port = 0
            with __import__("socket").socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            front = subprocess.Popen(
                [args.front, "front", "--data-dir", str(data), "--model", args.model, "--port", str(port), "--python", args.python,
                 "--repo", str(repo), "--python-workers", str(args.workers), "--worker-flags", "--no-auto-update"],
                env=env, stdout=log_file, stderr=log_file,
            )
            base = f"http://127.0.0.1:{port}"
            try:
                deadline = time.time() + 120
                while True:
                    try:
                        get(base + "/healthz")
                        break
                    except Exception:
                        if front.poll() is not None or time.time() > deadline:
                            raise RuntimeError("the front end did not start: " + (work / "front.log").read_text()[-2000:])
                        time.sleep(0.1)
                db = data / "library.sqlite"

                # 1. crawl through the front end, with calls arriving all the while
                t0 = time.time()

                # how many distinct pages the list's entries link (the README has other links too)
                import importlib

                sys.path.insert(0, str(MCP / "src"))
                targets = importlib.import_module("cpu_perf.corpus").load(importlib.import_module("cpu_perf.locate").locate(str(repo), data_dir=None)).targets
                result["targets"] = len(targets)
                result["readme_links"] = pages

                def crawled() -> None:
                    limit = time.time() + 600
                    while time.time() < limit:
                        st = statuses(db)
                        if sum(st.values()) >= len(targets) and not st.get("pending", 0):
                            return
                        time.sleep(0.5)

                crawl_log: list[dict] = []
                anyio.run(during, base + "/mcp", 4, crawled, crawl_log, args.ask)
                time.sleep(2)  # let a second fetch of anything show up
                st = statuses(db)
                doc_hits = {p: n for p, n in site.hits.items() if p.startswith("/doc/")}
                result["ask_during_crawl"] = args.ask
                result["crawl"] = {
                    "seconds": round(time.time() - t0, 1), "statuses": st, "pages_fetched": len(doc_hits), "fetches": sum(doc_hits.values()),
                    "pages_fetched_more_than_once": sum(1 for n in doc_hits.values() if n > 1),
                    "calls_during": len(crawl_log), "failed_calls_during": sum(1 for c in crawl_log if c["error"]),
                    "first_failures": [c for c in crawl_log if c["error"]][:3],
                }
                checks["every target indexed"] = st.get("indexed", 0) == len(targets)
                checks["each page fetched exactly once"] = len(doc_hits) == len(targets) and (args.ask or all(n == 1 for n in doc_hits.values()))
                checks["no call failed during the crawl"] = len(crawl_log) > 0 and not any(c["error"] for c in crawl_log)
                last = max(int(re.search(r"(\d+)", p).group(1)) for p in doc_hits)
                found = anyio.run(one_call, base + "/mcp", "lookup", {"query": f"zebra{last}quokka", "scope": "sources"})
                checks["a page crawled during the run is found afterwards"] = f"/doc/{last}.html" in found
                checks["search is semantic and keyword"] = "semantic + keyword" in found
                result["health_after_crawl"] = get(base + "/healthz")

                # 2. a worker dies
                kids = children(front.pid)
                victim = kids[0]
                kill_log: list[dict] = []

                def killed_and_back() -> None:
                    time.sleep(1)
                    os.kill(victim, signal.SIGKILL)
                    result["killed_at"] = time.time()
                    limit = time.time() + 120
                    while time.time() < limit:
                        h = get(base + "/healthz")
                        if h.get("restarts", 0) >= 1 and h.get("ready") == args.workers:
                            result["back_after_s"] = round(time.time() - result["killed_at"], 2)
                            break
                        time.sleep(0.05)
                    time.sleep(1)

                anyio.run(during, base + "/mcp", 4, killed_and_back, kill_log)
                health = get(base + "/healthz")
                failed = [c for c in kill_log if c["error"]]
                result["worker_kill"] = {"health": health, "calls": len(kill_log), "failed_calls": len(failed), "failures": failed[:5], "back_after_s": result.pop("back_after_s", None)}
                result.pop("killed_at", None)
                checks["killed worker was started again"] = health.get("restarts", 0) >= 1 and health.get("ready") == args.workers and len(children(front.pid)) == args.workers
                checks["at most the calls in flight on the killed worker failed"] = len(failed) <= 4

                # 3. SIGTERM
                kids = children(front.pid)
                t = time.time()
                front.send_signal(signal.SIGTERM)
                try:
                    code = front.wait(15)
                except subprocess.TimeoutExpired:
                    code = None
                gone = time.time() + 10
                while any(alive(k) for k in kids) and time.time() < gone:
                    time.sleep(0.05)
                result["sigterm"] = {"exit_code": code, "seconds": round(time.time() - t, 2), "workers_left": sum(alive(k) for k in kids)}
                checks["SIGTERM stops the front end and its workers"] = code == 0 and not any(alive(k) for k in kids)
            finally:
                if front.poll() is None:
                    front.kill()
                result["front_log_tail"] = (work / "front.log").read_text()[-1500:]
                if args.out and (data / "library.sqlite").exists() and os.environ.get("FRONT_OPS_KEEP"):
                    import shutil

                    shutil.copytree(data, Path(os.environ["FRONT_OPS_KEEP"]), dirs_exist_ok=True)
    result["passed"] = all(checks.values()) and len(checks) == 8
    Path(args.out).write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps({k: v for k, v in result.items() if k != "front_log_tail"}, indent=1))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
