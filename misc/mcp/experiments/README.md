# cpu-perf memory lifecycle experiment

This local POC targets the installed `cpu-perf 0.1.1` release at upstream tag
`mcp-v0.1.1`, commit `deb5a0bac46760503b6f4a2608bdfed470c8532e`.
The original `library/service.py` and `library/store.py` match the installed
files byte for byte. Measurements were collected against the release's corpus;
the proposed source changes also apply to current upstream `main`.

No installed package, Claude configuration, live server, or production library
was changed. Tests and measurements use isolated databases. The measurement
reads the existing embedding model cache with downloads disabled.

## Changes

1. **Load embeddings on demand.** Starting an idle library no longer loads
   `minishlab/potion-base-8M`. A semantic search, live fetch needing embeddings,
   or maintenance writer doing indexing/backfill starts a background load.
   Requests continue with keyword search while loading; concurrent requests
   share one load. Model loading does not hold the shared crawl writer lock.
   A separate nonblocking reservation coordinates cold background maintainers
   through loading and backfill; foreground searches and ready writers bypass it.
   When the model becomes ready, local result-cache keys change and maintenance
   wakes to backfill missing vectors. Explicit CLI indexing can still wait for
   readiness. Disabled/unavailable models retain keyword fallback without
   repeated loading attempts.
2. **Give each thread's SQLite connection an owner.** A small thread-local
   owner registers an explicit `Connection.close()` finalizer. On the tested
   CPython runtime, dropping the thread's local state closes the connection
   promptly even when cyclic garbage collection is disabled. SQLite's own
   reference cycles no longer determine when the native connection closes.
   Explicit `Store.close()` remains idempotent and subsequent calls reopen it,
   including rebuilding the connection-local FTS vocabulary table.
3. **Serialize model-cache initialization within a process.** Separate library
   services requesting the same model share one initialization. Different model
   names do not wait on a global initialization lock.

This ownership approach also covers short-lived request threads and future
worker call sites, rather than adding cleanup only to the crawler.

The initial synchronous lazy-loading POC was reviewed by three independent
Mistral Large 4 sessions through Vibe at its highest supported thinking level
(`high`). They identified two availability regressions: concurrent requests
waiting on model initialization, and initialization holding the shared writer
lock. This revision addresses both with background loading and immediate
keyword fallback. Shutdown releases explicit readiness waiters and prevents a
late loader from publishing into a stopped service. The regression tests below
validate these changes; the three reviews predate this revision.

## Results on this machine

Three paired runs, each in fresh sequential processes, alternating baseline
and POC order. Both use the same installed Python 3.14 interpreter,
dependencies, corpus, cached model, synthetic library, and query.
Memory is proportional set size (PSS), accounting for shared mappings.

Host: Intel Core Ultra 7 155U (Meteor Lake), 12 physical cores / 14 logical CPUs,
64 GB nominal RAM, Linux x86-64. Processes were not pinned; the retirement test
uses one worker at a time, and native model libraries use their default thread
settings. Frequency was not fixed and the machine was thermally throttled.
At PR preparation, SMT and turbo were enabled with the `powersave` governor;
these settings were not sampled during each measurement. The prebuilt CPython
3.14 interpreter reports Clang 20.1.4; compiler flags for its dependencies were
not recorded. These are memory-lifetime observations, not latency or throughput
claims. The raw results include per-phase thread counts and the OS version.

| Measurement | Installed baseline | POC |
| --- | ---: | ---: |
| Median idle PSS | 176.9 MiB | 107.9 MiB |
| Median PSS after model readiness and semantic search | 193.4 MiB | 193.8 MiB |
| PSS growth after 30 retired worker threads | 18.7 MiB | 0.4 MiB |
| PSS growth after 60 retired worker threads | 37.2 MiB | 0.4 MiB |
| Database-file descriptors after 30 workers | 31 | 2 |
| Database-file descriptors after 60 workers | 61 | 2 |

Idle reduction: **69.0 MiB per process (39.0%)**. If twenty instances all remain
in this idle state, the extrapolated reduction is approximately **1.35 GiB**.
This is not a measurement of twenty deployed instances.

The harness records the first response separately, then explicitly waits for
model readiness outside the request path before comparing semantic results.
This distinguishes immediate keyword availability from eventual semantic
equivalence. The POC has no model loaded before the first query.
All three POC cold requests returned keyword passages while the model loaded.
After readiness, all six runs returned identical passage IDs, text, scores,
and signals for the semantic fixture query, including repeated calls.

The worker-retirement case deliberately disables cyclic GC and scans a 4 MiB
synthetic table to exercise SQLite page caches. It measures connection lifetime
under thread churn, not the exact cause or size of the live 399 MiB outlier.
SQLite can keep an already-closed connection's descriptor for reuse while
another connection holds the file open. The POC therefore checks bounded
descriptor counts across two batches, rather than requiring zero extra fds.
This corrected an overly strict assertion in the first measurement attempt;
no implementation change was needed for that correction.

Raw per-run evidence and source hashes: [memory-poc-results.json](memory-poc-results.json).
Measurement runner: [memory_poc.py](memory_poc.py).

## Validation

- Full suite on upstream `main` plus the patch: **156 passed, 2 skipped** in
  29.34 seconds. The CLI `--selftest` also passes.
- Seventeen lifecycle regression cases pass, using events to hold model loading
  stalled while checking request completion and lock availability.
- Coverage includes thread cleanup without cyclic GC, connection reopening,
  idle startup, concurrent cold keyword searches, subsequent semantic searches,
  cache refresh, writer-lock availability, background-client coordination,
  vector backfill, crawling, live fetching, stop during loading, and sticky
  keyword fallback after model loading fails.
- Existing suite also covers MCP tools, concurrent writers, and a multi-process
  library soak test. The two optional tests requiring `CPU_PERF_EVAL_DB` were
  skipped; the production library was not used for evaluation.
- `git diff --check` passes.

## Reproduce

From the repository root, use the Python and dependency installation serving
an unchanged cpu-perf 0.1.1 package. Replace the two paths below for that environment.
Installing pytest into `.poc/test-deps` does not modify that installation.

```bash
CPUPERF_PYTHON=/path/to/installed/cpu-perf/environment/bin/python
CPUPERF_BASELINE=/path/to/installed/cpu-perf/environment/lib/python3.14/site-packages
uv pip install --target .poc/test-deps 'pytest==9.2.0'

PYTHONPATH="$PWD/misc/mcp/src:$PWD/.poc/test-deps" HF_HUB_OFFLINE=1 \
  "$CPUPERF_PYTHON" -B -m pytest misc/mcp/tests -q --basetemp=.poc/pytest-full

"$CPUPERF_PYTHON" -B misc/mcp/experiments/memory_poc.py \
  --baseline "$CPUPERF_BASELINE" \
  --output misc/mcp/experiments/memory-poc-results.json --repeats 3
```

The measurement runner requires Linux `/proc` and an already-cached default
model. Fixture databases are created under `.poc/measurements` and removed
after each run. The optional `--scratch` argument selects another directory.

## Limits and next step

- Lazy loading starts model initialization on demand; it does not unload the
  model afterward. Active search clients still pay for separate model copies.
  Cold requests use keyword results until initialization completes. Cached-model
  timings are in the raw data, but this thermally throttled machine was not used
  for a latency claim. Shutdown does not wait for the daemon loader; it cannot
  cancel an underlying model-library download already in progress.
- Automatic indexing remains enabled by default. A process doing real indexing
  work will still load its model. Idle measurements disable automatic indexing
  and updates to isolate startup, using a fully embedded fixture library.
- Search equivalence was checked on four synthetic documents; this is not a
  production relevance evaluation or proof against every input.
- Prompt thread-owner cleanup was verified on CPython 3.14. Alternate Python
  runtimes may finalize objects differently and were not evaluated.
- A long-running, real-workload test in one isolated client is the next step
  before changing the global launcher. Sharing one HTTP server across clients
  remains a separate way to remove most per-session duplication.
