"""Passage search in a native helper process (experimental).

With CPU_PERF_SEARCH_DAEMON set to the `cpu-perf-search-poc` binary, the
server starts it as a child and sends it each search: the query, the options
and the query embedding computed here. The helper runs the same search as
`Retriever.search` on its own read-only connections, in parallel across
cores; this process only waits on a socket, without the interpreter lock.
The model, abstracts and every write stay here.

It is a separate process on purpose. Loaded into this one, the helper's
SQLite and Python's would be two copies of the library on one file, which
cannot see each other's locks; that crashed in testing.

With CPU_PERF_SEARCH_DAEMON_EMBED=1 as well, and the model already in the
local Hugging Face cache, the helper also embeds the query, so this process
never loads the model for searching (it still does to index new passages).

If the helper cannot start, or stops answering, searches fall back to the
Python retriever.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import secrets
import subprocess
import threading
from pathlib import Path

from .embed import DEFAULT_MODEL, embedding_enabled
from .retrieve import Passage, Retriever

log = logging.getLogger("cpu_perf.sidecar")

START_TIMEOUT = 15.0
PASSAGE_FIELDS = ("id", "source_url", "doc_url", "title", "kind", "page", "heading", "text", "score", "entry_ids", "sections", "signals")


def binary() -> str | None:
    return os.environ.get("CPU_PERF_SEARCH_DAEMON") or None


def cached_model_dir(name: str | None) -> Path | None:
    """Where the Hugging Face cache already holds this model, or None (nothing is downloaded here)."""
    name = name or os.environ.get("CPU_PERF_EMBED_MODEL") or DEFAULT_MODEL
    if not embedding_enabled(name) or name.lower().startswith("hashing") or "/" not in name:
        return None
    hub = os.environ.get("HF_HUB_CACHE") or os.path.join(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface", "hub")
    snapshots = Path(hub) / ("models--" + name.replace("/", "--")) / "snapshots"
    for snap in sorted(snapshots.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True):
        if all((snap / f).exists() for f in ("model.safetensors", "tokenizer.json", "config.json")):
            return snap
    return None


class SidecarRetriever(Retriever):
    def __init__(self, store, embedder_getter=lambda: None, expander=None, *, path: str | None = None, workers: int = 8,
                 model_dir: Path | None = None, attach: tuple[str, int, str, bool] | None = None):
        """path: start the helper as a child. attach: (host, port, token, embeds) of one already running,
        as the front end (`cpu-perf-search-poc front`) gives each of its Python workers."""
        super().__init__(store, embedder_getter, expander)
        self._local = threading.local()
        self._failed = False
        self._proc = None
        self._active = True
        if attach is not None:
            self._host, self._port, self._token, self.embeds = attach
            return
        self.embeds = model_dir is not None  # the helper embeds queries; this process need not load the model
        self._token = secrets.token_hex(16)
        self._proc = subprocess.Popen(
            [path, "serve", "--db", str(store.path), "--port", "0", "--workers", str(workers), "--exit-on-stdin-close",
             *(["--model", str(model_dir), "--map-model"] if model_dir else ["--keyword-only"])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={**os.environ, "CPU_PERF_SEARCH_TOKEN": self._token},
        )
        line: list[bytes] = []
        reader = threading.Thread(target=lambda: line.append(self._proc.stdout.readline()), daemon=True)
        reader.start()
        reader.join(START_TIMEOUT)
        words = line[0].decode().split() if line else []
        if len(words) != 2 or words[0] != "listening":
            self.close()
            raise RuntimeError("the search helper did not start")
        self._host, _, port = words[1].rpartition(":")
        self._port = int(port)

    def close(self) -> None:
        """Stop the helper, if this process started it. It also leaves on its own when this process does."""
        self._active = False
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _post(self, body: bytes) -> dict:
        """One request on this thread's connection, reconnecting once if it went stale."""
        for attempt in (0, 1):
            con = getattr(self._local, "con", None)
            if con is None:
                con = self._local.con = http.client.HTTPConnection(self._host, self._port, timeout=30)
            try:
                con.request("POST", "/internal/search", body, {"content-type": "application/json", "x-cpu-perf-token": self._token})
                resp = con.getresponse()
                data = resp.read()
                if resp.status != 200:
                    raise RuntimeError(f"search helper answered {resp.status}")
                return json.loads(data)
            except (OSError, http.client.HTTPException):
                con.close()
                self._local.con = None
                if attempt:
                    raise
        raise RuntimeError("unreachable")

    def search(
        self,
        query: str,
        *,
        limit: int = 8,
        boost_urls: set[str] | None = None,
        sections: set[int] | None = None,
        source_url: str | None = None,
        per_source: int = 2,
        candidates: int = 60,
        prefer_urls: list[str] | None = None,
        listed_only: bool = False,
    ) -> tuple[list[Passage], dict]:
        fallback = dict(limit=limit, boost_urls=boost_urls, sections=sections, source_url=source_url, per_source=per_source,
                        candidates=candidates, prefer_urls=prefer_urls, listed_only=listed_only)
        if self._failed or not self._active:
            self.embeds = False  # the Python retriever embeds with this process's own model
            return super().search(query, **fallback)
        emb = None if self.embeds else self.embedder_getter()
        qvec = [float(x) for x in self._embed(emb, query)] if emb is not None else None
        body = json.dumps({
            "query": query, "qvec": qvec, "embed": self.embeds,
            "opts": {"limit": limit, "boost_urls": sorted(boost_urls or ()), "sections": sorted(sections or ()), "source_url": source_url,
                     "per_source": per_source, "candidates": candidates, "prefer_urls": list(prefer_urls or ()), "listed_only": listed_only},
        }).encode()
        try:
            out = self._post(body)
        except Exception as exc:
            self._failed = True
            self.embeds = False
            log.warning("search helper failed (%s: %s); using the Python retriever from here on", type(exc).__name__, exc)
            return super().search(query, **fallback)
        meta = out["meta"]
        meta["semantic_enabled"] = self.embeds or emb is not None
        return [Passage(*(p[f] for f in PASSAGE_FIELDS)) for p in out["passages"]], meta


def make_retriever(store, embedder_getter, expander=None, embed_model: str | None = None) -> Retriever:
    """The helper-backed retriever when CPU_PERF_SEARCH_DAEMON names it, the Python one otherwise."""
    url = os.environ.get("CPU_PERF_SEARCH_URL")
    if url:  # a worker of the front end: the engine is already running
        host, _, port = url.rpartition(":")
        embeds = os.environ.get("CPU_PERF_SEARCH_EMBEDS") == "1"
        try:
            return SidecarRetriever(store, embedder_getter, expander, attach=(host, int(port), os.environ.get("CPU_PERF_SEARCH_TOKEN", ""), embeds))
        except Exception as exc:
            log.warning("search engine at %s unusable (%s: %s); using the Python retriever", url, type(exc).__name__, exc)
            return Retriever(store, embedder_getter, expander)
    path = binary()
    if path:
        helper_embeds = os.environ.get("CPU_PERF_SEARCH_DAEMON_EMBED", "").strip().lower() in ("1", "true", "yes", "on")
        try:
            model_dir = cached_model_dir(embed_model) if helper_embeds else None
            return SidecarRetriever(store, embedder_getter, expander, path=path, model_dir=model_dir)
        except Exception as exc:
            log.warning("search helper unavailable (%s: %s); using the Python retriever", type(exc).__name__, exc)
    return Retriever(store, embedder_getter, expander)
