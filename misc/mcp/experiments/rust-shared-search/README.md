# Shared native search daemon: experiment

Does one native Rust daemon shared by many MCP clients use materially less
memory than one shared patched-Python server, while returning the same search
results? This directory holds the POC, the harness and the measurements.

It builds on the lazy-embedding branch (`poc/lazy-embedding-sqlite-cleanup`,
commit `d6cef76`). No Python source is changed here, nothing is installed or
deployed, and no existing library is read: every run uses a fixture built from
this repository's own text.

## Answer

On this host, with one shared process serving all clients:

| | Shared Python | Shared Rust | Difference |
|---|---:|---:|---:|
| Idle, model not loaded | 109.5 MiB | 3.9 MiB | 105.6 MiB |
| Model loaded | 218.0 MiB | 76.8 MiB | 141.2 MiB |
| After load from 1, 5 and 20 clients | 216.3 MiB | 79.3 MiB | 137.0 MiB |
| Lifetime peak | 268.2 MiB | 98.3 MiB | 169.9 MiB |

Search results are the same: 632 of 632 reference cases match the Python
retriever exactly once the order of equal similarity scores is fixed (see
[Result parity](#result-parity)).

Three things qualify that table:

1. **Sharing is the larger saving, and Python already supports it.** Twenty
   separate patched stdio servers measured 2,061 MiB idle and 4,255 MiB with
   every model loaded; one shared Python server over HTTP measured 104 and
   213 MiB (see [Shared Python](#shared-python)). Rust removes a further 105
   to 170 MiB.
2. **The Rust figure is a floor for a full port.** The daemon serves passage
   search only. The Python process also holds the reading list, its search
   index, the editorial record, the benchmarks, twelve other tools, resources
   and prompts. A port of those would add memory that is not measured here.
3. **Memory is macOS physical footprint, not PSS.** macOS has no PSS. With
   one process per server the two measure nearly the same thing, but the
   numbers are not directly comparable with the Linux PSS figures in
   `../README.md`.

A later step keeps the Python server and hands only passage search to the
Rust engine as a helper process; see
[Rust for latency](#rust-for-latency-the-search-helper).

Under concurrent load the gap is in latency rather than memory: with 20 busy
clients sending new queries, Rust served 1,733 requests/s at a 15 ms p99 and
Python as it stood 88 requests/s at a 290 ms p99. Most of Python's shortfall
was thread contention, and a small change on this branch recovers it: 348
requests/s at a 66 ms p99 with the new default of two search threads, 636 at
35 ms with one.

## Shared Python

The follow-up to the comparison above: what it takes for one Python server to
serve every client, measured on the same host and fixture.

### Separate processes against one shared server

`scripts/stdio_fleet.py` starts N stdio servers the way N clients each
launching `cpu-perf` would, all on one library, and sums their memory; then
one HTTP server that the same N clients would share. Each client does one
search. One run.

| Clients | Separate, idle | Separate, models loaded | Shared, idle | Shared, model loaded |
|---:|---:|---:|---:|---:|
| 1 | 102.9 MiB | 212.2 MiB | 103.8 MiB | 213.3 MiB |
| 5 | 514.5 MiB | 1,060.5 MiB | 103.6 MiB | 213.1 MiB |
| 20 | 2,060.6 MiB | 4,255.4 MiB | 103.6 MiB | 212.9 MiB |

Separate processes cost 103 MiB each idle and 213 MiB each once they have
searched, with almost nothing shared between them. The shared server does not
grow with attached clients.

### Why it slowed down with many clients, and the fix

The 88 requests/s at 20 clients is not specific to HTTP. Calling the
retriever directly from threads gives 423 searches/s from one thread, 373
from four and 101 from twenty, with CPU per search rising from 2.3 to 32.5
ms; even query planning, which is pure Python, drops from 38,659 to 7,213
operations/s. Limiting BLAS and tokenizer threads changed nothing. Searching
holds the interpreter lock, so threads beyond one only contend, and the
server ran each tool call on a pool of up to 40.

`src/cpu_perf/server.py` on this branch now runs searches (`ask`, `lookup`,
`search`, `fetch`, `library_status`) through a limiter of
`CPU_PERF_WORKER_THREADS` threads, default 2; further calls wait their turn.
`read_source` and the source resource, which can wait up to 40 s on a live
fetch, keep the unbounded pool so they cannot hold up searches. A test checks
the bound. The Python suite passes (158 passed, 2 skipped).

New queries, three runs each, medians:

| Search threads | 1 client | 5 clients | 20 clients | p99 at 20 | Peak MiB | After load MiB |
|---|---:|---:|---:|---:|---:|---:|
| 40 (before) | 329 req/s | 292 req/s | 88 req/s | 289.9 ms | 268.2 | 216.3 |
| 2 (new default) | 332 req/s | 350 req/s | 348 req/s | 65.9 ms | 229.0 | 182.2 |
| 1 | 326 req/s | 557 req/s | 636 req/s | 35.2 ms | 224.8 | 175.1 |
| Rust daemon, 8 | 547 req/s | 1,934 req/s | 1,733 req/s | 15.0 ms | 98.3 | 79.3 |

One thread is fastest and smallest, because each thread also keeps its own
SQLite connection. Two is the default so that one unexpectedly slow call does
not stall every client; that is a judgement, not a measurement. No request
failed in any configuration. Cached answers are unaffected (about 3,000
requests/s at 20 clients either way).

### What a shared deployment needs (not done here)

Nothing was installed or reconfigured. For reference:

- Run one server: `cpu-perf serve --transport http --port 8000`. It binds
  127.0.0.1 by default. Unlike stdio, nothing starts it on demand, so it needs
  a service manager (a launchd agent or a systemd user unit).
- Point each client at `http://127.0.0.1:8000/mcp` instead of launching
  `uvx cpu-perf`. Clients that only speak stdio need a stdio-to-HTTP proxy;
  none was built or measured.
- The endpoint has no authentication. On loopback any local process, and any
  local user, can call it.
- The server process is then long-lived, so whatever grows slowly over days
  matters more than it did for short client sessions. Only minutes were
  measured.

## End to end: what a client experiences

`scripts/e2e.py` drives the official MCP Python client through a scripted
session: connect, list the tools, then ten calls (`ask`, `lookup` on sources
and on the list, `search`, `fetch`, `get_entry`, `get_section`,
`check_evidence`, `ask` in full detail, `library_status`). 1, 5 and 20
sessions start at the same moment. Every session asks different questions, so
nothing is answered from another session's cache. Timings are taken in the
client. Five runs; sessions pooled, p50 (p95).

- **Original stdio**: cpu-perf 0.1.1 source, one server process per client.
- **Patched stdio**: this branch, one server process per client.
- **Shared, 40 threads**: this branch, one HTTP server, as before the limit.
- **Shared**: this branch, one HTTP server, default limit of 2 search threads.

A stdio session includes launching its server, because a client configured
with a command does that on every start. Shared figures are for a server that
is already running and has served earlier sessions.

**Starting a session and making its first ten calls (ms)**

| Clients | Original stdio | Patched stdio | Shared, 40 threads | Shared |
|---:|---:|---:|---:|---:|
| 1 | 506 (586) | 459 (482) | 65 (69) | 65 (70) |
| 5 | 709 (858) | 619 (660) | 152 (160) | 149 (187) |
| 20 | 1,849 (2,248) | 1,720 (1,987) | 1,085 (1,384) | 422 (432) |

**From launch to the first answer from `ask` (ms)**

| Clients | Original stdio | Patched stdio | Shared |
|---:|---:|---:|---:|
| 1 | 465 (527) | 427 (444) | 31 (36) |
| 5 | 607 (690) | 556 (594) | 54 (66) |
| 20 | 1,627 (2,093) | 1,457 (1,752) | 96 (126) |

Nearly all of the stdio time is the server process starting: connecting takes
442 ms for one client and 1,554 ms when twenty start together, against 9 and
27 ms to a running shared server.

**Server CPU and memory for the whole test (both passes, all sessions)**

| Clients | Original stdio | Patched stdio | Shared |
|---:|---:|---:|---:|
| 1 | 0.60 s, 215 MiB | 0.57 s, 213 MiB | 0.07 s, 217 MiB |
| 5 | 3.95 s, 1,080 MiB | 3.76 s, 1,068 MiB | 0.26 s, 223 MiB |
| 20 | 21.17 s, 4,381 MiB | 20.52 s, 4,312 MiB | 0.89 s, 264 MiB |

**Ten more calls on the established session (ms for all ten)**

| Clients, all busy at once | Original stdio | Patched stdio | Shared, 40 threads | Shared |
|---:|---:|---:|---:|---:|
| 1 | 102 (112) | 109 (113) | 27 (28) | 28 (30) |
| 5 | 88 (188) | 134 (136) | 95 (107) | 89 (145) |
| 20 | 105 (307) | 132 (320) | 1,058 (1,210) | 361 (368) |

No session failed and no tool returned an error in any configuration.

What this shows, and what it does not:

- **Starting is where the shared server wins**: a session's first ten calls
  finish 7.8 times sooner for one client and 4.4 times sooner when twenty
  start together, the first answer arrives in 31 ms instead of 465 ms, and the
  work costs 24 times less CPU at twenty clients.
- **A single call on an established session is no faster.** The median call
  takes 1.7 ms either way with one client. The one-client row of the last
  table favours the shared server only because each stdio process pays its
  own one-off first semantic search (40 to 70 ms) and the long-lived server
  has already paid it.
- **Twenty clients all calling at the same instant are slower on the shared
  server**: 361 ms for ten calls against 105 to 132 ms, because twenty
  separate interpreters run in parallel across the machine's cores and one
  Python server searches on two threads. Counting the start as well, the shared
  session is still shorter (783 against 1,954 ms). This is the case the Rust
  daemon addresses; it implements `lookup` only, so it could not run this
  script.
- **The thread limit matters most here**: without it the shared server takes
  1,058 ms for those ten calls. Limits of 1, 4 and 8 give 339, 373 and 517 ms
  (`results/e2e-sessions-thread-limits.json`).
- The patch from PR #19 changes little end to end (459 against 506 ms for one
  client). Its effect is on idle memory, which a ten-call session that
  searches does not show.

Not covered: `uvx` resolving and launching the package, which real stdio
clients add on every start and which would lengthen the stdio figures; live
fetching and crawling, which were off; `read_source`; anything on a library
of realistic size. The twenty sessions are driven by one Python client
process, the same for every configuration. Twenty sessions starting in the
same instant is a burst, not typical use.

The first sessions after a shared server starts are close to the running
figures (50, 135 and 540 ms for 1, 5 and 20 clients); the second set pays the
one-off first semantic search (114 ms for one client).

## Rust for latency: the search helper

The one case the shared Python server lost was many clients calling at the
same instant, because searching holds the interpreter lock. This section is
the attempt to fix that with the Rust engine while keeping every Python tool.

### What was tried

1. **A Python extension (PyO3) around the engine: fast, and unsafe.** It
   matched Python on all 632 cases and scaled across threads, but about one
   run in five the server died with a bus error inside Python's own SQLite
   (`walIndexReadHdr`). The extension carries its own SQLite, so the process
   held two copies working on one database file, which cannot see each
   other's locks or shared-memory state. Python from `uv` links SQLite
   statically and exports none of it, so the extension cannot share
   Python's copy. The extension was removed.
2. **The engine as a helper process: what is here now.** With
   `CPU_PERF_SEARCH_DAEMON` set to the `cpu-perf-search-poc` binary, the
   Python server starts it as a child (`src/cpu_perf/library/sidecar.py`) and
   sends each passage search to it over loopback HTTP: the query, the options
   and the query embedding from Python's own model. Two processes on one
   SQLite file is the supported arrangement. The helper holds no model, binds
   an ephemeral loopback port, requires a per-start token, and exits when the
   server does. If it cannot start or stops answering, searches fall back to
   the Python retriever.

Profiling first showed the retriever is 54 to 65% of `ask` and `search` and
93% of `lookup` on sources, so this is where the lock was held.

Two changes to the engine itself, both keeping parity (632 of 632 and 628 of
628 against the tie-stable references, also when called through the helper):
a bounded cache of the 4,096 most recently used passages, emptied whenever
the library changes, and the concept-floor test done on hashed tokens stored
with each cached passage instead of rebuilding a set per candidate. A search
on this fixture went from 1.78 to 0.55 ms. The daemon also now picks up
vectors added during a crawl.

### Results

Same host and fixture. The Python test suite passes without the helper and
with it enabled for every library the tests create (159 passed, 2 skipped
both ways; the tests started the helper 35 times and none was left running).

`lookup` on sources, new queries, three runs, medians:

| Server | 1 client | 5 clients | 20 clients | p99 at 1 / 5 / 20 |
|---|---:|---:|---:|---:|
| Python, 2 search threads | 332 req/s | 350 req/s | 348 req/s | 4.3 / 18.0 / 65.9 ms |
| Python with the helper | 731 req/s | 1,517 req/s | 1,571 req/s | 2.3 / 7.5 / 18.6 ms |
| Rust daemon alone, before these changes | 547 req/s | 1,934 req/s | 1,733 req/s | 2.6 / 3.8 / 15.0 ms |
| Rust daemon alone, now | 1,635 req/s | 5,324 req/s | 4,085 req/s | 1.1 / 1.8 / 7.3 ms |

Cached answers are unchanged (about 3,100 requests/s). Memory for the Python
server and its helper together: 107.7 MiB idle, 218.1 MiB with the model
loaded, 246.3 MiB peak, against 103.8, 213.7 and 229.0 MiB without the
helper. The daemon alone now peaks at 105.2 MiB (98.3 before the cache).

End-to-end sessions (`scripts/e2e.py`, eight runs, median of each run's
median, server already running):

| Clients | Session start plus ten calls | Ten more calls, all clients busy |
|---:|---:|---:|
| 1, Python | 43 ms | 25 ms |
| 1, with helper | 32 ms | 18 ms |
| 5, Python | 115 ms | 88 ms |
| 5, with helper | 65 ms | 42 ms |
| 20, Python | 409 ms | 361 ms |
| 20, with helper | 205 ms | 171 ms |

No session failed in any of the eight runs. Timings in this batch are lower
than in the earlier end-to-end section because the machine was quieter;
compare within a table. One of the eight runs was disturbed by other work on
the machine (every configuration slowed in that run), which is why medians of
runs are shown.

### What is left, and why

- **Twenty simultaneous clients are still slower than twenty separate
  processes** for calls on an established session: 171 ms for ten calls
  against 105 to 132 ms. Search is no longer the cost. Each request spends
  roughly 0.8 ms in Python's MCP and HTTP handling under the interpreter
  lock (`get_entry`, which does no search, takes 0.8 ms), and 200 requests
  times 0.8 ms is 160 ms. Only serving the protocol outside Python (the Rust
  daemon as the front end, or a full port) or several Python processes
  removes that.
- **More search threads do not help and can hurt.** With the helper, 2, 4
  and 8 threads give 205, 202 and 209 ms for twenty clients, and 4 threads
  made cached answers slower in one run, because those are pure Python. The
  default stays 2. On the larger library below, where a search takes 8 ms in
  the helper, 2 threads become the limit instead.
- **Larger library** (35,280 passages, one run): Python with the helper
  serves 122, 275 and 248 requests/s at 1, 5 and 20 clients (p99 104 ms at
  20); the daemon alone 138, 555 and 749. SQLite's full-text search
  dominates there, the passage cache covers a ninth of the library, and the
  gain over Python alone is smaller than on the small fixture.
- **Packaging.** The helper is a native binary that would have to be built
  per platform and shipped beside a package that is pure Python today.
- The helper endpoint is loopback only and token-protected, but the token is
  passed in the child's environment; other processes of the same user could
  read it.

## At a realistic library size

A library file on this machine is 67 MB (only its size was read; it was not
opened). The fixtures were 10 MB and 168 MB, so the rounds above bracketed
the real size without measuring it. `build_fixture.py --replicas 8` gives
14,112 passages in 70 MB, and everything in this section uses that.

### Where a search goes at that size, and what was changed

`cpu-perf-search-poc profile` times each phase of a search in the engine.

| ms per search | Before | After |
|---|---:|---:|
| Query plan | 0.07 | 0.07 |
| Keyword query (FTS5) | 0.72 | run together: 1.11 |
| Expansion query (FTS5) | 0.95 | |
| Vector scan | 1.03 | |
| Reading passages | 0.31 | 0.30 |
| Floor, scoring, output | 0.05 | 0.05 |
| Total | 3.16 | 1.53 |

- **Vector scan, 1.03 to 0.44 ms**: the similarity loop kept eight partial
  sums and now keeps thirty-two, which lets the compiler run four vector
  accumulators instead of waiting on one.
- **The three retrievals run side by side** on libraries of 4,000 passages
  or more: the keyword query, the expansion query (on a second connection)
  and the vector scan do not depend on each other. One search goes from 2.53
  to 1.53 ms. With 5 or 20 busy clients throughput is unchanged (the cores
  are already in use); the daemon's peak memory rises from 145 to 169 MiB
  because of the extra connections.
- **Tried and dropped**: memory-mapping the database and larger page caches
  (within 4%: the time is computing BM25, not reading pages), and FTS5's
  `ORDER BY rank` in place of sorting on `bm25()` (slower, 1.10 against 0.72
  ms for the keyword query).

Parity after these changes: 632 of 632 and 628 of 628 against the tie-stable
references, and 632 of 632 through the helper from Python.

### The helper can embed the query too

With `CPU_PERF_SEARCH_DAEMON_EMBED=1` and the model already in the local
Hugging Face cache, the helper embeds each query and the Python server never
loads the model to search. Python server plus helper, small fixture, three
runs:

| | Helper, Python embeds | Helper embeds |
|---|---:|---:|
| Model loaded | 218.1 MiB | 155.1 MiB |
| Lifetime peak | 246.3 MiB | 179.9 MiB |
| First search | keyword answer, semantic after 171 ms | semantic, 61 ms |

All 53 questions return the same passages in the same order as the Rust
daemon alone. The Python suite passes in this mode as well (159 passed, 2
skipped). The saving lasts only while nothing is being indexed: a crawl or a
vector backfill still loads the model into the Python process, and it stays
loaded.

### End to end at this size

`scripts/e2e.py` on the 14,112-passage fixture, five runs, median of each
run's median. "Final" is the Python server with the helper embedding queries
and two search threads.

| Clients | | Original stdio | Shared Python | Final |
|---:|---|---:|---:|---:|
| 1 | Session start plus ten calls | 587 ms | 58 ms | 33 ms |
| 1 | Launch to first answer | 476 ms | 20 ms | 11 ms |
| 1 | Ten more calls | 37 ms | 36 ms | 20 ms |
| 20 | Session start plus ten calls | 1,965 ms | 538 ms | 233 ms |
| 20 | Launch to first answer | 1,655 ms | 98 ms | 50 ms |
| 20 | Ten more calls, all busy | 91 ms | 476 ms | 191 ms |
| 20 | Server CPU for the test | 22.39 s | 1.60 s | 0.93 s |
| 20 | Server memory | 4,728 MiB | 290 MiB | 220 MiB |

No session failed. At this size an established single session is faster as
well (20 against 37 ms for ten calls), which it was not on the small fixture.
Twenty clients calling at the same instant remain slower than twenty separate
processes (191 against 91 ms), for the reason given above: Python's
per-request handling.

### Twelve minutes under load

`scripts/soak.py`: five clients sending new queries back to back to the final
configuration. 680,109 requests, no errors, 945 requests/s, p99 10.1 ms, worst
request 83 ms. Server plus helper went from 229.5 MiB after one minute to
233.3 MiB after twelve, about 6 bytes per request, with growth slowing but
not yet flat (0.6 MiB in the last five minutes). That rules out a leak per
request of any size that matters; it says nothing about anything that grows
with time rather than with requests, such as the maintenance pass.

### Measured and left alone

- **Starting the Python server takes about 375 ms**: 120 to 260 ms importing
  the MCP SDK, 61 ms importing the brain and its models, 149 ms building the
  list's search index from the repository text, 25 ms reading the files. The
  index build is the one part that belongs to this package and could be
  cached on disk. It matters only for clients that stay on stdio; a shared
  server pays it once.
- **Answer sizes** over the 53 questions (median characters, roughly four to
  a token): `ask` brief 6,598, `ask` full 14,718, `lookup` on sources with
  ten passages 12,916, `lookup` on the list 3,311, `search` 1,595. In a brief
  `ask`, about 770 characters are the "How to answer" instructions repeated
  on every call. Whether any of this can shrink without hurting answers
  needs a relevance evaluation on a real library, which was not available.

## The Rust front end

The remaining slow case was many clients calling at the same instant: one
Python process handles the protocol and the non-search work of every request
under one interpreter lock. `cpu-perf-search-poc front` removes that limit
without porting any tool:

- It listens on the public port, owns the search engine and the model, and
  starts N Python `cpu-perf` servers as workers.
- Each MCP request goes, unchanged, to the worker with the fewest requests in
  hand, and the answer comes back unchanged. Every tool, resource and prompt
  therefore behaves exactly as the Python server does.
- The workers send their passage searches back to the front end
  (`CPU_PERF_SEARCH_URL`, set for them), so there is one engine and one model
  however many workers run, and no worker loads the model to search.
- Workers exit when the front end does, including when it is killed (checked
  with `kill -9`: both workers gone within 3 s). It accepts loopback `Host`
  names only, as the Python server does, and the search endpoint needs the
  per-start token.

`scripts/e2e.py`, 14,112-passage fixture, five runs, median of each run's
median; "ten more calls" also shows the pooled p95.

| Clients | | Original stdio | Python + helper | Front, 2 workers | Front, 4 workers | Front, 8 workers |
|---:|---|---:|---:|---:|---:|---:|
| 1 | Session start plus ten calls | 575 ms | 37 ms | 39 ms | 35 ms | 34 ms |
| 1 | Ten more calls | 37 ms | 21 ms | 22 ms | 23 ms | 24 ms |
| 5 | Ten more calls | 40 ms | 51 ms | 37 ms | 36 ms | 37 ms |
| 20 | Session start plus ten calls | 1,885 ms | 228 ms | 192 ms | 162 ms | 157 ms |
| 20 | Ten more calls, all busy | 93 (176) ms | 184 (435) ms | 124 (133) ms | 95 (126) ms | 95 (102) ms |
| 20 | Server CPU for the test | 22.45 s | 0.90 s | 1.22 s | 1.47 s | 1.60 s |
| 20 | Server memory | 4,736 MiB | 221 MiB | 349 MiB | 583 MiB | 1,018 MiB |

No session failed. With four workers, twenty clients calling at once are
served as fast as twenty separate processes (95 against 93 ms) with a
steadier tail, at an eighth of the memory and a fifteenth of the CPU. Eight
workers add memory and nothing else. That every configuration with enough
parallelism stops near 95 ms suggests the single Python test client is the
limit there; this was not verified.

The cost is memory: about 107 MiB per worker (the Python process with the
list and its index, no model). Two workers is the middle setting: 124 ms and
349 MiB.

Limits of the front end as written:

- Each worker keeps its own result cache, so a repeated question is only a
  cache hit when it reaches the same worker.
- A call that is in flight on a worker when it dies fails; it is not sent again.
- `ask` reads a source it wants and the library lacks on the spot, in
  whichever worker took the call, so with N workers a page can be fetched up
  to N times before it is indexed (see below). Separate stdio servers do the
  same today.
- Requests are forwarded whole and answered whole; server-sent event streams
  are not proxied. The Python server is run in its JSON-response mode, where
  it does not use them.

### Crawling, a worker dying, and stopping

`scripts/front_ops.py` runs the front end on an empty library with indexing
on, against a copy of this repository whose 289 linked sources point at a
local web site, with four clients calling throughout. The workers are
confined to 127.0.0.1 for the run. All eight checks pass
(`results/front-ops.json`):

- **Crawl:** all 289 sources indexed, each page fetched exactly once, although
  all four workers run the maintenance loop; the crawl lock decides which one
  crawls. None of 33,054 calls made during the crawl failed, and a page
  crawled during the run is found by a search afterwards, semantic and
  keyword. On the library this produced, the engine matches the Python
  retriever on 548 of 548 cases.
- **On-demand reads:** with `ask` among the calls, 19 pages were fetched more
  than once: 308 fetches with one worker, 339 with four.
- **A worker killed with SIGKILL** is started again on the same port, with a
  pause that doubles for a worker that keeps dying; it was answering again
  after 1.1 s. No call failed in that run; in another, the one call in flight
  on the killed worker did. `/healthz` reports ready workers and restarts.
- **SIGTERM** (and SIGINT) stops the front end and all workers in 0.24 s.
- A new data directory works: the engine opens the library after the workers
  have created it.

## A second pass, from a profile

After the front end, a sampling profile of the engine (`sample` on macOS,
14,112-passage fixture, the three retrievals run one after another) showed
where a search's 2.7 ms of CPU went. Three things stood out, none of them where
the earlier work had looked.

**Half of each keyword query was reading passage lengths.** FTS5's `bm25()`
needs each matching passage's token count and reads it from the `_docsize`
table: one prepared-statement run and one B-tree lookup per matching row. It
also walks every phrase's whole match list once more per query, to count the
passages that contain it. `src/rank.rs` registers `bm25_lens`, an FTS5
ranking function that does the same arithmetic with the lengths in one array
(4 bytes a passage, reloaded when the library changes) and the per-phrase
counts passed in by the engine, which caches them per library generation.

The scores are the same doubles as `bm25()`'s. SQLite is C, and its compiler
fuses some of the multiply-adds in that function and not others (its
vectorised loop does not fuse the final sum; the scalar remainder does), so
`bm25_lens` fuses the same ones. `cpu-perf-search-poc rank-check` compares
both functions on every row the benchmark questions match: 44,180, 353,528
and 883,600 scores on the three fixtures, none different. A row the array
does not know is read the way `bm25()` reads it, and any error falls back to
`bm25()`. `CPU_PERF_FAST_RANK=0` turns it off.

**The dot product spent as long adding up as multiplying.** The compiler had
vectorised the int8-by-float loop, then added its 32 partial sums one after
another, about as many cycles a row as the row itself. `dot` is now written
with NEON intrinsics on arm64: eight accumulators, folded pairwise.

**The Python list search re-tokenised its documents on every search.**
`SearchIndex._snippet` tokenised up to 200 sentences of each returned note,
claim or benchmark document to choose a snippet; a profile of `ask` put a
third of its Python time there. The sentence tokens are now kept per document
(at most 2,048 documents; 6.6 MiB if all 1,265 of this list's are held).

Engine alone, per search, runs alternated with the previous build (other work
was running on the machine, so the absolute figures move by about 10% between
passes; the two builds were always measured back to back):

| | Before | After |
|---|---:|---:|
| Keyword query | 0.75 ms | 0.33 ms |
| Expansion query | 0.99 ms | 0.45 ms |
| Vector scan and top-k | 0.47 ms | 0.22 ms |
| Whole search, retrievals in sequence | 2.7 ms | 1.5 ms |
| Whole search, retrievals in parallel (the default at this size) | 1.5 ms | 1.0 ms |

Parity is unchanged: 632 of 632 and 628 of 628 cases against the tie-stable
reference, and the dump of every case is identical to the previous build's.

End to end (`scripts/e2e.py`, server already running, two repetitions of three
runs, medians; `results/e2e-sessions-rank.json`):

| | | Before | Engine changes | Plus the Python cache |
|---|---|---:|---:|---:|
| Python + helper, 20 clients | Ten more calls | 178 ms | 164 ms | 131 ms |
| | Server CPU for the test | 0.90 s | 0.68 s | 0.60 s |
| Python + helper, 5 clients | Ten more calls | 45 ms | 43 ms | 35 ms |
| Front, 4 workers, 20 clients | Ten more calls | 95 ms | 88 ms | 84 ms |
| | Server CPU for the test | 1.46 s | 1.15 s | 1.07 s |
| Either, 1 client | Ten more calls | 20 to 26 ms | 19 to 24 ms | 19 to 23 ms |

Server memory did not move (222 MiB and 582 MiB against 223 and 593). The
Python suite passes (159 passed, 2 skipped).

What a single client waits for is now mostly not search. Per call, with one
client through the front end: `get_entry` and `library_status`, which search
nothing, take 1.0 ms; `lookup` on sources 2.9 ms; `ask` 4.4 ms. With twenty
clients the calls that search nothing take 5 to 7 ms each, so the test's one
Python client process and the MCP plumbing are the floor there, not the
engine.

Measured in this pass and left alone:

- Compiling the passage-row statement once (`json_each` instead of a new
  `IN (...)` list each search): 0.29 against 0.30 ms, reverted.
- A different allocator: `free` is 1% of the profile.
- Profile-guided optimisation: the hot code left is SQLite's FTS5 match-list
  walking, which is C built by a different compiler than the Rust code; it
  needs a two-compiler profile build and was not tried.

What is left, in order of size: reading and tokenising passages the row cache
does not hold (0.3 ms a search; a cache of every passage would cost about
4 KiB each); FTS5 building per-row match positions to count term frequency
(about a fifth of the remaining CPU); the hand-off to the thread pool for the
parallel retrievals (about 0.1 ms); and, above the engine, the Python work in
`ask` outside search (about 0.8 ms) and the MCP round trip itself (1.0 ms).

The cpu-perf server itself was asked what to try, against the fixture copy
(`ask`, five questions on PGO, allocators, short fork-join tasks, tail
latency and core types). The fixture holds this repository's own text, not
the 287 linked papers, so it answered with the list's sections and entries
(8.4 profile-guided and post-link optimisation, 9.2 locks and allocators,
9.4 work stealing, 12.3 sub-millisecond services) and no passages from the
sources. Those set the candidate list above; the profile chose among them.

## On a real library

Everything above uses fixtures built from this repository's text. This
section repeats the checks on a file copy of the author's own library:
14,402 passages from 208 indexed sources (papers, manuals, documentation).
The original was read once, by `cp`; nothing opened it.

`build_fixture.py --existing` writes the Python retriever's answers for a
library that is already there.

- **Parity:** 634 of 634 cases identical, against the stock reference as well
  as the tie-stable one (a real library has no duplicate passages to tie), no
  score difference, 0 of 14,402 index forms different
  (`results/parity-real-library.json`).
- **Ranking:** `rank-check` compares 293,753 scores with `bm25()`; none differ.
- **Engine:** 1.52 ms a search before the second pass, 1.03 ms after, the
  same as on the 14,112-passage fixture.

End to end, three runs, server already running
(`results/e2e-sessions-real-library.json`):

| Clients | | Original stdio | Shared Python | Python + helper | Front, 4 workers |
|---:|---|---:|---:|---:|---:|
| 1 | Session start plus ten calls | 560 ms | 53 ms | 30 ms | 33 ms |
| 1 | Ten more calls | 49 ms | 32 ms | 22 ms | 24 ms |
| 5 | Session start plus ten calls | 769 ms | 155 ms | 58 ms | 52 ms |
| 5 | Ten more calls | 47 ms | 106 ms | 40 ms | 34 ms |
| 20 | Session start plus ten calls | 2,106 ms | 648 ms | 186 ms | 149 ms |
| 20 | Ten more calls (p95) | 152 (571) ms | 540 (592) ms | 144 (183) ms | 91 (100) ms |
| 20 | Server CPU for the test | 22.95 s | 1.76 s | 0.64 s | 1.15 s |
| 20 | Server memory | 4,744 MiB | 263 MiB | 218 MiB | 579 MiB |

No session failed. The original's figures are each process's first session,
which is the only one a stdio server has. On real text the original is slower
with twenty clients than on the fixture (152 against 93 ms), and the shared
Python server without the helper much slower (540 ms); the helper and the
front end are where they were.

### The Python side, profiled again

With the helper attached, on this library, per call inside the server
process (no MCP): `ask` 2.1 ms, of which 1.15 ms is the helper round trip
(0.99 ms in the engine), 0.5 ms the list search and 0.3 ms choosing snippet
windows. `lookup` on sources 1.3 ms, `search` 1.5 ms, `lookup` on the list
0.18 ms, `check_evidence` 0.32 ms. Nothing is left the size of the
re-tokenising found in the first pass. One small thing was changed: the
near-spelling lookup for unknown query words is kept per word (`lookup` on
the list 0.18 to 0.16 ms).

## What the POC supports

One MCP tool, `lookup`, for `scope="sources"`, over streamable HTTP in the same
stateless JSON mode `cpu-perf serve --transport http` uses, built on the
official Rust MCP SDK (`rmcp` 3.12.1) and `model2vec-rs` 0.6.0. It reads the
library SQLite file the Python package writes; it never writes to it.

Ported from `library/retrieve.py`, `library/store.py` and `text.py`, and
covered by the parity cases:

| Behaviour | Ported | Parity-tested |
|---|---|---|
| Tokenising, British/American folding, stemming, identifier joins | yes | every passage's index form recomputed: 0 of 1,764 differ |
| Query plan: common-term dropping, 24-term cap, synonym phrases, stems, identifiers, concepts | yes | 53 of 53 plans identical |
| FTS5 BM25 over primary terms and over expansions | yes (`bm25_lens`, the same doubles as `bm25`) | yes, and `rank-check` |
| Query embedding with `minishlab/potion-base-8M` | yes | max abs difference 8.9e-8, cosine 1.0 |
| int8 vector similarity and top-k | yes | yes |
| Reciprocal rank fusion (k=60, expansion weight 0.4) | yes | yes |
| Concept floor, with the semantic top-5 and exact-identifier exemptions | yes | yes |
| Table prior (0.6) | yes | yes |
| Section filter (`sections`) | yes | yes |
| One-source search (`source_url`, as `read_source(query=...)` uses) | yes | yes |
| Per-source limit | yes | yes |
| `listed_only` | yes | yes |
| Preferred sources first (`prefer_urls`) and list boost (`boost_urls`) | yes | yes |
| Citation URL with PDF page, title fallback, line-end hyphen cleanup | yes | yes |
| Result cache (256) and query-embedding cache (512), bounded | yes | load tests only |

Not ported, so a full replacement would still need them:

- Every other tool (`ask`, `search`, `fetch`, `get_entry`, `read_source`, ...),
  resources, prompts and completions; the list corpus and its own search index.
- `lookup` for scopes other than `sources`.
- The "Listed as ..." lines and the list's own title for a source, which need
  the corpus. The fixture uses entry ids the list does not know, so Python
  prints neither and the answers compare like for like.
- Crawling, extraction, chunking, indexing, vector backfill and every other
  write. The daemon needs a library built by the Python package.
- Abstract extraction (`lead_passage`).
- Keyword answers while the model loads. Python answers the first search
  from keywords and loads the model in the background; the daemon loads the
  model inside the first search (35 ms here) and answers semantically.
- Vector refresh differs slightly: the daemon reloads vectors as soon as
  `vec_epoch` changes, where Python waits up to 30 s between full reloads.
- `str.casefold()` is approximated by lower-casing plus sharp s. Only ASCII
  letters and digits form tokens, so this matters for a handful of code points;
  none occur in the fixture.
- stdio transport, DNS-rebinding configuration, logging, the daily list update.

## Result parity

`scripts/build_fixture.py` runs the Python `Retriever` over 53 questions (the
test suite's evaluation questions plus identifier, spelling, stop-word and
long-question cases), each in keyword-only and semantic mode and in six
variants: default, `limit=10`, one section, `listed_only`, one source, and
preferred plus boosted URLs. That gives 632 cases. `cpu-perf-search-poc dump`
answers the same cases and `scripts/check_parity.py` compares passage ids in
order, scores (tolerance 0.0015 on a 3-decimal score), signals, citation URL,
title, page, heading, text and the `meta` counters.

| Reference | Identical cases |
|---|---:|
| Python as shipped | 548 of 632 |
| Python with equal similarities ordered by passage id | 632 of 632 |
| Keyword-only cases, Python as shipped | 314 of 314 |

The 84 differing cases are all semantic. The fixture has 1,764 passages but
only 1,585 distinct vectors, because boilerplate repeats across benchmark
directories. The retriever picks semantic candidates with `numpy.argpartition`
and an unstable `argsort`, so the order among passages with identical vectors
is an accident of NumPy's selection algorithm. The daemon orders them by
passage id. When the reference is generated with that same order
(`golden-stable-ties.json`), every case matches, with no score difference at
all. In every case that returns anything (584), the first passage is the same
against either reference.

Over MCP, comparing the two running servers' `lookup` answers for the 53
questions: 51 return the same passages in the same order, 52 the same set and
53 the same first passage, for the same reason.

On the replicated fixture below, where every passage has 20 identical copies,
the same check gives 462 of 628 against Python as shipped and 628 of 628
against the tie-stable reference.

This is implementation parity on a fixture, not a relevance evaluation.

## Measurements

Host: Apple M6, 12 logical CPUs, 16 GB, macOS 27.0.1. Python 3.13.15, NumPy
2.5.5, model2vec 0.12.1, mcp 2.3.0, SQLite 3.53.1. Rust 1.99.1 release build,
thin LTO, bundled SQLite via rusqlite 0.43.0. The machine was otherwise
lightly used (load average about 0.5 before the runs); frequency, core type
and thermal state were not controlled or recorded.

Fixture: 124 tracked text files of this repository at `d6cef76`, 1,764
passages, 10.0 MB library, plus the 287 listed sources registered as the
server does on start.

Method: three runs per server, alternating order. Each run starts one server
on its own copy of the library, waits 3 s and records idle memory, sends one
search (cold), waits until answers are semantic, waits 3 s and records warm
memory, then runs six load phases of 2 s warm-up plus 10 s measured, sampling
the server every 100 ms. Tables show medians; ranges are min to max.

Both servers: settings as they were before the search-thread limit described
under [Shared Python](#shared-python). Python runs tool calls on a pool of up
to 40 threads, one SQLite connection per thread. The daemon allows 8 concurrent searches, one
read-only connection each.

| Server state (one shared process) | Python MiB | range | Rust MiB | range | Python / Rust |
|---|---:|---:|---:|---:|---:|
| Idle, before any search | 109.5 | 108.7-109.9 | 3.9 | 3.8-3.9 | 28.2x |
| Model loaded, after first searches | 218.0 | 217.6-218.5 | 76.8 | 76.7-76.9 | 2.8x |
| After all load phases | 216.3 | 208.1-256.8 | 79.3 | 79.2-79.7 | 2.7x |
| Lifetime peak | 268.2 | | 98.3 | | 2.7x |

| Resident size (MiB) | Python | Rust |
|---|---:|---:|
| Idle | 127.6 | 8.1 |
| Model loaded | 243.5 | 82.7 |
| After load | 300.9 | 87.1 |

| Start and first search | Python | Rust |
|---|---:|---:|
| Process start to /healthz (s) | 0.45 | 0.07 |
| First search (ms) | 12.6 | 35.5 |
| First search used the model | no (keyword answer) | yes |
| Semantic answers from (ms after first search) | 143 | 38 |

**Varied queries.** Each request joins a few words of one question with a few
of another, so almost every query misses the caches.

| Clients | Server | req/s | p50 ms | p95 ms | p99 ms | max ms | errors | peak MiB | CPU cores | CPU ms/req |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | Python | 329 | 3.02 | 3.86 | 4.26 | 6.1 | 0 | 228.8 | 0.94 | 2.864 |
| 1 | Rust | 547 | 1.84 | 2.34 | 2.59 | 2.9 | 0 | 83.5 | 0.98 | 1.788 |
| 5 | Python | 292 | 17.22 | 22.02 | 25.60 | 44.7 | 0 | 247.1 | 1.65 | 5.648 |
| 5 | Rust | 1934 | 2.60 | 3.40 | 3.77 | 6.0 | 0 | 98.2 | 4.78 | 2.470 |
| 20 | Python | 88 | 228.05 | 268.12 | 289.87 | 371.5 | 0 | 268.2 | 3.18 | 36.044 |
| 20 | Rust | 1733 | 11.53 | 13.92 | 15.01 | 17.0 | 0 | 78.6 | 6.96 | 4.005 |

**Repeated queries.** Eight questions in rotation, answered from the result
cache after the first pass.

| Clients | Server | req/s | p50 ms | p95 ms | p99 ms | max ms | errors | peak MiB | CPU cores | CPU ms/req |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | Python | 1984 | 0.50 | 0.53 | 0.56 | 21.2 | 0 | 268.2 | 0.65 | 0.328 |
| 1 | Rust | 19929 | 0.05 | 0.06 | 0.07 | 0.2 | 0 | 78.6 | 0.82 | 0.041 |
| 5 | Python | 3110 | 1.60 | 1.77 | 1.87 | 22.2 | 0 | 267.3 | 0.98 | 0.315 |
| 5 | Rust | 50265 | 0.10 | 0.14 | 0.16 | 0.4 | 0 | 78.7 | 2.45 | 0.049 |
| 20 | Python | 3412 | 5.67 | 6.81 | 7.89 | 31.4 | 0 | 267.9 | 1.10 | 0.322 |
| 20 | Rust | 96480 | 0.20 | 0.32 | 0.42 | 3.4 | 0 | 79.2 | 7.04 | 0.073 |

No request failed in any phase. The load generator is a separate process
(peak 17.4 MiB) and is not included in any server figure. "peak MiB" is the
highest footprint sampled during that phase; it carries over from earlier
phases of the same run.

Reading these:

- A single client sees 3.0 ms from Python and 1.8 ms from Rust for a new
  query. Both spend most of that in the same SQLite FTS5 queries.
- Python's throughput on new queries falls as clients are added (329, 292,
  88 requests/s) and its CPU per request rises from 2.9 to 36 ms. This is
  contention between worker threads; see [Shared Python](#shared-python) for
  the diagnosis and the fix.
- The load is closed-loop and saturating: every client sends its next request
  the moment the last returns. MCP clients driven by people are idle almost
  all the time, so 20 attached clients will rarely be 20 concurrent searches.
  The percentiles describe service time under N busy clients and are subject
  to coordinated omission.
- At 96,000 requests/s the cached-answer figures for Rust may be limited by
  the load generator, not the server.

### Larger library (synthetic)

The same corpus stored 20 times under distinct URLs: 35,280 passages, 168 MB.
This only shows how memory and latency move with library size; duplicated
text is not a realistic library. Two runs, 8 s phases.

| | Python | Rust |
|---|---:|---:|
| Idle MiB | 110.8 | 5.9 |
| Model loaded MiB | 234.4 | 86.9 |
| After load MiB | 214.7 | 107.4 |
| Lifetime peak MiB | 373.2 | 108.9 |
| Varied, 1 client: req/s, p99 ms | 97, 20.7 | 120, 19.9 |
| Varied, 5 clients: req/s, p99 ms | 56, 238.2 | 504, 18.8 |
| Varied, 20 clients: req/s, p99 ms | 48, 995.3 | 666, 45.8 |

With a larger index a single query costs nearly the same in both (10.0 against
8.0 ms p50): SQLite dominates and the language around it matters little.

### Where the daemon's memory goes

`vmmap -summary` of the warm daemon: 31.8 MiB of live large allocations (the
model's 7.56 million float32 weights are 28.8 MiB), 11.7 MiB of small
allocations (tokenizer, vectors, caches), and 30.9 MiB in an empty large
region: the buffer `model2vec-rs` reads `model.safetensors` into before copying
the weights, freed but kept by the allocator.

`--map-model` reads the weights through a memory map instead. Two runs:

| Rust daemon | Default | `--map-model` |
|---|---:|---:|
| Model loaded | 76.8 MiB | 47.9 MiB |
| After load from 1, 5 and 20 clients | 79.3 MiB | 83.5 MiB |
| Lifetime peak | 98.3 MiB | 83.5 MiB |

So the kept buffer inflates the warm figure by about 29 MiB, but under load
the default build reuses that region for working memory and both settle near
80 MiB. Roughly 35 MiB of working memory under 20 clients (eight connections'
page caches, the result cache, request buffers) was not broken down further.

Earlier planning guesses were 20 to 50 MiB idle and 60 to 120 MiB warm. Idle
came in far below (3.9 MiB, because nothing is loaded until the first search);
warm landed inside the range.

## Limits

- One host, one operating system, three runs. No Linux PSS measurement.
- The fixture is small (1,764 passages) and made of this repository's text.
  The size of a real crawled library was not examined; the replicated fixture
  is the only evidence about scale.
- The daemon implements one tool. Memory, and the amount of code to keep in
  step with the Python retriever, would both grow in a full port.
- Parity is exact only against a tie-stable reference; against NumPy's own
  order, passages with identical vectors can swap places.
- The separate-process comparison is one run with one search per client.
- The search-thread limit was measured on `lookup` only. `ask` does more
  Python work per call and should gain at least as much, but was not measured.
- Clients configured as `uvx cpu-perf` over stdio cannot use either shared
  server without a configuration change to an HTTP URL, or a small stdio
  proxy per client. Neither was built or measured.
- `rmcp` 3.12.1 and `model2vec-rs` 0.6.0 were used as published; their own
  correctness was checked only through the parity cases above.

## Reproduce

Needs a Rust toolchain, an interpreter with cpu-perf's dependencies, and a
local copy of `minishlab/potion-base-8M` (a Hugging Face cache snapshot
directory works). From `misc/mcp/experiments/rust-shared-search`:

```sh
cargo build --release
FX=/tmp/shared-search-fixture
MODEL=~/.cache/huggingface/hub/models--minishlab--potion-base-8M/snapshots/<revision>

# fixture, questions and the Python reference answers
HF_HUB_OFFLINE=1 python scripts/build_fixture.py --out $FX

# parity
target/release/cpu-perf-search-poc dump --db $FX/data/library.sqlite --model $MODEL \
    --golden $FX/golden-stable-ties.json --out $FX/rust.json
python scripts/check_parity.py $FX/golden-stable-ties.json $FX/rust.json
target/release/cpu-perf-search-poc rank-check --db $FX/data/library.sqlite --model $MODEL --queries $FX/queries.json

# memory, latency, throughput (about 10 minutes)
python scripts/bench.py --fixture $FX --model $MODEL --bin target/release --out results.json
python scripts/report.py results.json
```

`git archive mcp-v0.1.1 misc/mcp/src | tar -x -C /tmp/base` then
`python scripts/e2e.py --fixture $FX --baseline-src /tmp/base/misc/mcp/src --out e2e.json`
runs the end-to-end sessions.
Add `--helper target/release/cpu-perf-search-poc --model $MODEL --configs front-4` for the front end.
Add `--helper target/release/cpu-perf-search-poc --configs shared-http,shared-helper-2`
for the search helper, or run any server with
`CPU_PERF_SEARCH_DAEMON=/path/to/cpu-perf-search-poc`.
`python scripts/stdio_fleet.py --fixture $FX --out fleet.json` measures
separate stdio servers against one shared server, and
`bench.py --servers python --python-env CPU_PERF_WORKER_THREADS=1` a given
thread limit. `build_fixture.py --replicas 20 --no-golden` builds the larger library;
`bench.py --servers rust --rust-flags=--map-model` measures the mapped load.
`src/constants.json` holds the word lists exported from `cpu_perf/text.py`;
regenerate it with `build_fixture.py --constants` if that module changes.

## Files

- `src/text.rs`, `src/engine.rs`: the tokenizer and retriever ports.
- `src/rank.rs`: `bm25_lens`, FTS5's BM25 without its per-row length read.
- `src/main.rs`: the MCP daemon and the `dump` command.
- `src/bin/loadgen.rs`: the closed-loop MCP load generator used for both servers.
- `scripts/`: fixture and reference builder, parity check, benchmark, report, stdio fleet, end-to-end sessions, soak, front-end operations.
- `results/shared-search-results.json`: the three main runs, raw and summarised.
- `results/shared-search-results-x20.json`: the larger-library runs.
- `results/shared-search-results-rust-map-model.json`: the `--map-model` runs.
- `results/shared-python-workers-{1,2}.json`: Python with the search-thread limit.
- `results/e2e-sessions.json`, `results/e2e-sessions-thread-limits.json`: the end-to-end sessions.
- `results/e2e-sessions-front.json`: the Rust front end.
- `results/e2e-sessions-rank.json`: before and after the second pass.
- `results/e2e-sessions-real-library.json`, `results/parity-real-library.json`: the real library.
- `results/front-ops.json`: the front end crawling, losing a worker and stopping.
- `results/e2e-sessions-real-size.json`, `results/shared-python-helper-embed.json`,
  `results/soak-python-helper.json`: the realistic-size section.
- `results/e2e-sessions-helper.json`, `results/shared-python-helper.json`,
  `results/shared-search-results-rust-row-cache.json`, `results/shared-search-results-x20-helper.json`:
  the search helper and the engine after the passage cache.
- `results/stdio-fleet.json`: separate stdio servers against one shared server.
- `results/parity-*.json`: parity reports against both references, both fixtures.

The `e2e-sessions*.json` files hold the summary and each run's totals. Per-session timings were dropped
to keep them small; `scripts/e2e.py --raw` records them.
