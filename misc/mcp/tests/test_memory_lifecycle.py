"""Idle clients defer the model; retired threads release SQLite immediately."""

from __future__ import annotations

import gc
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from cpu_perf.brain import Brain
from cpu_perf.corpus import CrawlTarget
from cpu_perf.library.chunk import Chunk
from cpu_perf.library import embed
from cpu_perf.library.crawler import CrawlLock
from cpu_perf.library.embed import HashingEmbedder
from cpu_perf.library.service import LibraryService
from cpu_perf.library.store import Store
from cpu_perf.net import FetchResult
import cpu_perf.library.service as service


@contextmanager
def library_at(tmp_path):
    value = LibraryService(SimpleNamespace(targets=[]), data_dir=tmp_path,
                           embed_model="hashing", auto_index=False, live_fetch=False)
    try:
        yield value
    finally:
        value.stop()
        if value._thread:
            value._thread.join(timeout=5)
        value._pool.shutdown(wait=True)
        value.store.close()


@pytest.fixture
def lib(tmp_path):
    with library_at(tmp_path) as value:
        yield value


def seed(lib, *, vectors=True):
    target = CrawlTarget(url="https://example.test/false-sharing", entry_ids=["4.3.5"],
                         sections=[4], title="False sharing")
    lib.corpus.targets = [target]
    lib.store.ensure_sources([target])
    text = "False sharing between cores on one cache line slows concurrent writes."
    chunks = [Chunk(ord=0, page=None, heading="False sharing", text=text)]
    emb = HashingEmbedder()
    lib.store.replace_chunks(target.url, chunks, emb.encode([text]) if vectors else None,
                             emb.name if vectors else None, status="indexed", title=target.title)
    return target


def test_thread_exit_closes_connection_without_cyclic_gc(tmp_path):
    store = Store(tmp_path / "library.sqlite")
    connections = []

    def worker():
        con = store._conn()
        con.execute("SELECT 1").fetchone()
        connections.append(con)  # Keep the connection alive to verify explicit closure.

    enabled = gc.isenabled()
    gc.disable()
    try:
        for _ in range(30):
            thread = threading.Thread(target=worker)
            thread.start()
            thread.join(timeout=5)
            assert not thread.is_alive()
        for con in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                con.execute("SELECT 1")
        # A worker retiring must not close the main thread's connection.
        assert store._conn().execute("SELECT 1").fetchone()[0] == 1
    finally:
        for con in connections:
            con.close()
        store.close()
        if enabled:
            gc.enable()


def test_close_is_idempotent_and_next_call_reopens(tmp_path):
    store = Store(tmp_path / "library.sqlite")
    old = store._conn()
    store.close()
    store.close()
    new = store._conn()
    assert new is not old
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        old.execute("SELECT 1")
    assert new.execute("SELECT 1").fetchone()[0] == 1
    store.close()


def test_idle_start_does_not_load_model(lib, monkeypatch):
    calls = []
    monkeypatch.setattr(service, "get_embedder", lambda name: calls.append(name) or HashingEmbedder())
    completed = threading.Event()
    maintain = lib.maintain

    def pass_once():
        try:
            return maintain()
        finally:
            completed.set()

    monkeypatch.setattr(lib, "maintain", pass_once)
    lib.start()
    assert completed.wait(5)
    assert calls == []
    assert lib.embedder_state == "not loaded"


@pytest.fixture
def stalled_model(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    loaders = []

    def load(name):
        loaders.append(threading.current_thread())
        entered.set()
        if not release.wait(15):
            raise TimeoutError("test did not release the model loader")
        return HashingEmbedder()

    monkeypatch.setattr(service, "get_embedder", load)
    yield SimpleNamespace(entered=entered, release=release, loaders=loaders)
    release.set()
    for thread in loaders:
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_first_searches_use_keywords_and_share_one_loader(lib, stalled_model):
    seed(lib)
    barrier = threading.Barrier(3)

    def search():
        barrier.wait(timeout=5)
        return lib.retriever.search("false sharing cache line")

    with ThreadPoolExecutor(max_workers=3) as pool:
        calls = [pool.submit(search) for _ in range(3)]
        assert stalled_model.entered.wait(5)
        for call in calls:
            passages, meta = call.result(timeout=5)
            assert passages and meta["keyword"] and meta["semantic"] == 0
    assert len(stalled_model.loaders) == 1
    assert lib.embedder_state == "loading"
    stalled_model.release.set()
    lib.load_embedder()
    passages, meta = lib.retriever.search("false sharing cache line")
    assert passages and meta["semantic"] > 0
    assert len(stalled_model.loaders) == 1


def test_idle_peer_stays_cold_through_first_writers_backfill(lib, stalled_model):
    seed(lib, vectors=False)
    with library_at(lib.data_dir) as peer:
        lib.maintain()
        assert stalled_model.entered.wait(5)
        peer.maintain()
        assert peer.embedder_state == "not loaded"
        stalled_model.release.set()
        lib.load_embedder()
        peer.maintain()
        assert peer.embedder_state == "not loaded"
        assert lib.maintain()["work"]
        assert peer.maintain() == {"work": False}
        assert peer.store.counts()["vectors"] == 1
        assert len(stalled_model.loaders) == 1
        assert not peer._background_model_lock.held_elsewhere()


def test_foreground_peer_can_load_and_backfill_while_cold_maintainer_is_stalled(lib, stalled_model, monkeypatch):
    seed(lib, vectors=False)
    lib.maintain()
    assert stalled_model.entered.wait(5)
    with library_at(lib.data_dir) as peer:
        with monkeypatch.context() as patch:
            patch.setattr(service, "get_embedder", lambda name: HashingEmbedder())
            assert peer.retriever.search("false sharing")[0]
            peer.load_embedder()
        assert peer.semantic_ready
        assert peer.maintain()["work"]
        assert peer.store.counts()["vectors"] == 1
        assert lib.embedder_state == "loading"
        lib.stop()
        assert not peer._background_model_lock.held_elsewhere()


def test_elected_peer_rechecks_work_after_another_writer_finishes(lib, stalled_model, monkeypatch):
    seed(lib, vectors=False)
    with library_at(lib.data_dir) as peer:
        with monkeypatch.context() as patch:
            patch.setattr(service, "get_embedder", lambda name: HashingEmbedder())
            peer.load_embedder()
        acquire = lib._background_model_lock.acquire

        def finish_then_acquire():
            assert peer.maintain()["work"]
            return acquire()

        monkeypatch.setattr(lib._background_model_lock, "acquire", finish_then_acquire)
        assert lib.maintain() == {"work": False}
        assert lib.store.counts()["vectors"] == 1
        assert lib.embedder_state == "not loaded"
        assert not peer._background_model_lock.held_elsewhere()
        assert stalled_model.loaders == []


def test_cached_search_uses_semantics_as_soon_as_model_is_ready(lib, stalled_model, corpus, index):
    seed(lib)
    brain = Brain(corpus, index, lib)
    generation = lib.store.generation()
    before = brain.search("false sharing", scope="sources")
    assert before.passages and "semantic" not in before.passages[0].signals
    assert brain.search("false sharing", scope="sources") is before
    stalled_model.release.set()
    lib.load_embedder()
    assert lib.store.generation() == generation
    after = brain.search("false sharing", scope="sources")
    assert "semantic" in after.passages[0].signals
    assert brain.search("false sharing", scope="sources") is after


def test_writer_releases_lock_while_loading_and_wakes_to_backfill(lib, stalled_model, monkeypatch):
    seed(lib, vectors=False)
    other_writer = CrawlLock(lib.data_dir / "crawl.lock")
    assert other_writer.acquire()
    try:
        assert lib.maintain() == {"work": True, "lock": "held elsewhere"}
        assert lib.embedder_state == "not loaded"
    finally:
        other_writer.release()

    backfilled = threading.Event()
    embed_missing = lib.crawler.embed_missing

    def backfill():
        assert lib.lock.held
        count = embed_missing()
        if count:
            backfilled.set()
        return count

    monkeypatch.setattr(lib.crawler, "embed_missing", backfill)
    lib.start()
    assert stalled_model.entered.wait(5)
    assert other_writer.acquire()
    try:
        assert lib.store.counts()["vectors"] == 0
    finally:
        other_writer.release()
    stalled_model.release.set()
    assert backfilled.wait(5)  # default maintenance interval is five minutes
    assert lib.store.counts()["vectors"] == 1
    assert len(stalled_model.loaders) == 1


@pytest.mark.parametrize("path", ["crawl", "live"])
def test_fetch_indexes_text_during_load_and_backfills(lib, stalled_model, monkeypatch, path):
    url = "https://example.test/article"
    target = CrawlTarget(url=url, entry_ids=["4.3.5"], sections=[4], title="False sharing")
    lib.corpus.targets = [target]
    content = b"False sharing occurs when two CPU cores write different words within one cache line."

    def fetch(url, **kwargs):
        return FetchResult(url, url, "ok", 200, "text/plain", content)

    if path == "live":
        lib.live_fetch = True
        monkeypatch.setattr(lib.live.fetcher, "fetch", fetch)
        assert lib.ensure_fetched(url).status == "indexed"
    else:
        lib.auto_index = True
        monkeypatch.setattr(lib.crawler.fetcher, "fetch", fetch)
        assert lib.maintain()["fetched"] == 1

    assert stalled_model.entered.wait(5)
    counts = lib.store.counts()
    assert counts["chunks"] > 0 and counts["vectors"] == 0
    passages, meta = lib.retriever.search("false sharing")
    assert passages and meta["keyword"] and meta["semantic"] == 0
    stalled_model.release.set()
    lib.load_embedder()
    assert lib.maintain()["work"]
    assert lib.store.counts()["vectors"] == counts["chunks"]
    assert lib.maintain() == {"work": False}


def test_stop_unblocks_explicit_waiters_and_discards_late_model(lib, stalled_model):
    seed(lib, vectors=False)
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiter = pool.submit(lib.load_embedder)
        assert stalled_model.entered.wait(5)
        lib.stop()
        waiter.result(timeout=5)
    stalled_model.release.set()
    stalled_model.loaders[0].join(timeout=5)
    assert not stalled_model.loaders[0].is_alive()
    assert lib.embedder() is lib.live.embedder is lib.crawler.embedder is None
    assert lib.maintain() == {"work": False}
    assert lib.embedder_state == "stopped"
    assert len(stalled_model.loaders) == 1


def test_stop_before_first_use_does_not_start_loader(lib, stalled_model):
    lib.stop()
    assert lib.embedder() is None
    lib.load_embedder()
    assert lib.embedder_state == "stopped"
    assert stalled_model.loaders == []


@pytest.mark.parametrize("failure", [False, True])
def test_unavailable_model_keeps_keyword_search_and_does_not_retry(lib, monkeypatch, failure):
    seed(lib, vectors=False)
    calls = []

    def load(name):
        calls.append(name)
        if failure:
            raise RuntimeError("model unavailable")
        return None

    monkeypatch.setattr(service, "get_embedder", load)
    assert lib.retriever.search("false sharing")[0]
    lib.load_embedder()
    passages, meta = lib.retriever.search("false sharing")
    assert passages and meta["semantic"] == 0
    assert lib.maintain() == {"work": False}
    assert calls == ["hashing"]
    assert lib.embedder_state == "unavailable (keyword search only)"


def test_same_model_shared_between_concurrent_loaders(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def load(model):
        calls.append(model)
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(embed.Model2VecEmbedder, "load", load)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(embed.get_embedder, "test-model/lifecycle")
        assert entered.wait(5)
        second = pool.submit(embed.get_embedder, "test-model/lifecycle")
        try:
            assert pool.submit(embed.get_embedder, "hashing-other").result(timeout=5)
        finally:
            release.set()
        assert first.result(timeout=5) is second.result(timeout=5)
    assert calls == [first.result()]


def test_close_reopens_with_fresh_vocabulary(lib):
    seed(lib)
    assert lib.store.term_df(["sharing"]) == {"sharing": 1}
    lib.store.close()
    assert lib.store.term_df(["sharing"]) == {"sharing": 1}
