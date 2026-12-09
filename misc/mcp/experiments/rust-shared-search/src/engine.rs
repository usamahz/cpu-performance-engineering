//! Port of the read path of `cpu_perf/library/store.py` and of
//! `cpu_perf/library/retrieve.py::Retriever.search`: the query plan, FTS5 BM25
//! over the reader's terms and their expansions, int8 vector similarity,
//! reciprocal rank fusion, the concept floor, the table prior, listed-source
//! preference and boost, section and source filters and the per-source cap.
//!
//! One `Engine` is shared by every client: one model, one vector matrix, one
//! source map, bounded caches and a bounded set of read-only connections.

use crate::rank;
use crate::text::{Phrase, Text, STEM_PREFIX};
use anyhow::{Context, Result};
use lru::LruCache;
use model2vec_rs::model::StaticModel;
use rusqlite::{params_from_iter, types::Value, Connection, OpenFlags};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::num::NonZeroUsize;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock, RwLock};
use std::time::Instant;

const RRF_K: f64 = 60.0;
const LIST_BOOST: f64 = 1.25;
const EXPANSION_WEIGHT: f64 = 0.4;
const TABLE_PRIOR: f64 = 0.6;
const COMMON_SHARE: f64 = 0.25;
const MAX_TERMS: usize = 24;
const PREFER_FLOOR: f64 = 0.5;
const SEMANTIC_TRUST: usize = 5;
const EMBEDDING_CACHE: usize = 512;

#[derive(Debug, Clone, Deserialize)]
#[serde(default)]
pub struct SearchOpts {
    pub limit: usize,
    pub boost_urls: Vec<String>,
    pub sections: Vec<i64>,
    pub source_url: Option<String>,
    pub per_source: usize,
    pub candidates: usize,
    pub prefer_urls: Vec<String>,
    pub listed_only: bool,
}

impl Default for SearchOpts {
    fn default() -> Self {
        SearchOpts {
            limit: 8,
            boost_urls: vec![],
            sections: vec![],
            source_url: None,
            per_source: 2,
            candidates: 60,
            prefer_urls: vec![],
            listed_only: false,
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct Passage {
    pub id: i64,
    pub source_url: String,
    pub doc_url: Option<String>,
    pub title: String,
    pub kind: Option<String>,
    pub page: Option<i64>,
    pub heading: Option<String>,
    pub text: String,
    pub score: f64,
    pub entry_ids: Vec<String>,
    pub sections: Vec<i64>,
    pub signals: Vec<String>,
    pub cite_url: String,
}

#[derive(Debug, Clone, Default, Serialize)]
pub struct Meta {
    pub keyword: usize,
    pub semantic: usize,
    pub dropped_terms: Vec<String>,
    pub unfetched: Vec<String>,
    pub below_floor: usize,
    pub took_ms: f64,
    pub semantic_enabled: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct Plan {
    pub primary: Vec<String>,
    pub expansions: Vec<Phrase>,
    pub stems: Vec<String>,
    pub identifiers: Vec<String>,
    pub dropped: Vec<String>,
    pub concepts: Vec<Vec<Phrase>>,
    pub domain: Vec<Vec<Phrase>>,
}

impl Plan {
    fn primary_parts(&self) -> Vec<String> {
        self.primary.iter().map(|t| format!("\"{t}\"")).collect()
    }

    fn expansion_parts(&self) -> Vec<String> {
        let mut parts: Vec<String> = Vec::new();
        for p in self.expansions.iter().map(|p| format!("\"{}\"", p.join(" "))).chain(self.stems.iter().map(|s| format!("\"{s}\""))) {
            if !parts.contains(&p) {
                parts.push(p);
            }
        }
        parts
    }
}

/// One keyword query: the MATCH expression and, when the fast ranking function
/// can be used, how many passages contain each of its phrases.
struct Fts {
    expr: String,
    counts: Option<Vec<u8>>,
}

struct Source {
    id: i64,
    chunks: i64,
    sections: Vec<i64>,
    ok: bool,
}

struct SourceMaps {
    generation: i64,
    chunk_count: i64,
    by_id: HashMap<i64, Arc<Source>>,
    by_url: HashMap<String, Arc<Source>>,
}

struct Vectors {
    epoch: String,
    ids: Vec<i64>,
    mat: Vec<i8>,
    dim: usize,
    checked: Mutex<Instant>, // when newly stored vectors were last looked for
}

const APPEND_CHECK: std::time::Duration = std::time::Duration::from_secs(1);

fn read_vectors(c: &Conn, after: Option<i64>, mut dim: usize) -> Option<(Vec<i64>, Vec<i8>, usize)> {
    let mut ids: Vec<i64> = Vec::new();
    let mut mat: Vec<i8> = Vec::new();
    let mut stmt = c.con.prepare_cached("SELECT chunk_id, vec FROM vectors WHERE chunk_id > ? ORDER BY chunk_id").ok()?;
    let mut rows = stmt.query([after.unwrap_or(i64::MIN)]).ok()?;
    while let Ok(Some(r)) = rows.next() {
        let id: i64 = r.get(0).ok()?;
        let blob = r.get_ref(1).ok()?.as_blob().ok()?;
        if dim == 0 {
            dim = blob.len();
        }
        if blob.len() != dim {
            continue;
        }
        ids.push(id);
        mat.extend(blob.iter().map(|b| *b as i8));
    }
    Some((ids, mat, dim))
}

struct Row {
    page: Option<i64>,
    heading: Option<String>,
    text: String,
    url: String,
    doc_url: Option<String>,
    title: Option<String>,
    kind: Option<String>,
    entry_ids: Vec<String>,
    sections: Vec<i64>,
    /// the passage's index form with a space either side, for phrase tests
    seq: String,
    /// sorted hashes of the index form's tokens, for word tests
    tokens: Vec<u64>,
    is_table: bool,
}

/// Passages searches keep coming back to, so a search does not re-read and
/// re-tokenise the same rows. Emptied whenever the library changes.
struct RowCache {
    generation: i64,
    rows: LruCache<i64, Arc<Row>>,
}

const ROW_CACHE: usize = 4096; // about 4 KiB a passage
const PARALLEL_FROM: i64 = 4000;

/// Where a search spends its time, summed over every search of the process:
/// plan (tokens, term frequencies), keyword query, expansion query, vectors,
/// preferred sources, reading passages, the floor and scoring, building output.
pub const PHASES: [&str; 8] = ["plan", "keyword", "expansion", "vectors", "preferred", "rows", "score", "output"];
pub static PHASE_NS: [std::sync::atomic::AtomicU64; 8] = [const { std::sync::atomic::AtomicU64::new(0) }; 8];
pub static SEARCHES: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

struct Lap(Instant);

impl Lap {
    fn mark(&mut self, phase: usize) {
        let now = Instant::now();
        PHASE_NS[phase].fetch_add((now - self.0).as_nanos() as u64, std::sync::atomic::Ordering::Relaxed);
        self.0 = now;
    }
}

fn fnv(word: &str) -> u64 {
    word.bytes().fold(0xcbf2_9ce4_8422_2325u64, |h, b| (h ^ b as u64).wrapping_mul(0x0000_0100_0000_01b3))
}

struct Conn {
    con: Connection,
    vocab: bool,
    /// this connection has `bm25_lens`
    ranked: bool,
}

/// How many passages contain a phrase, for the library generation it was counted in.
struct PhraseCounts {
    generation: i64,
    counts: HashMap<String, i64>,
}

const PHRASE_COUNTS: usize = 50_000;

pub struct Engine {
    db: PathBuf,
    model_dir: Option<PathBuf>,
    map_model: bool,
    pub text: Text,
    pool: Mutex<Vec<Conn>>,
    model: OnceLock<Option<StaticModel>>,
    sources: RwLock<Option<Arc<SourceMaps>>>,
    vectors: RwLock<Option<Arc<Vectors>>>,
    embeddings: Mutex<LruCache<String, Arc<Vec<f32>>>>,
    rows: Mutex<RowCache>,
    rank: Arc<rank::Shared>,
    phrase_counts: Mutex<PhraseCounts>,
    /// rank with `bm25_lens` instead of FTS5's `bm25` (CPU_PERF_FAST_RANK=0 turns it off)
    fast_rank: bool,
    /// passages from which the three retrievals of a search run in parallel
    parallel_from: i64,
}

fn json_list<T: serde::de::DeserializeOwned>(raw: Option<String>) -> Vec<T> {
    raw.and_then(|s| serde_json::from_str(&s).ok()).unwrap_or_default()
}

/// `extract.clean_text`: PDFium's line-end hyphen marker and the break after it.
fn clean_text(text: &str) -> String {
    if !text.contains('\u{FFFE}') {
        return text.to_string();
    }
    let mut out = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        if c != '\u{FFFE}' {
            out.push(c);
            continue;
        }
        let mut look = chars.clone();
        match look.next() {
            Some('\n') => {
                chars.next();
            }
            Some('\r') if look.next() == Some('\n') => {
                chars.next();
                chars.next();
            }
            _ => {}
        }
    }
    out
}

/// `grammar.url_key(url, keep_fragment=False)`: https, lower-case host without
/// www., default ports and the trailing slash dropped.
pub fn url_key(url: &str) -> String {
    let u = url.trim();
    let rest = match u.find(':') {
        Some(i)
            if i > 0
                && u.as_bytes()[0].is_ascii_alphabetic()
                && u[..i].bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.')) =>
        {
            &u[i + 1..]
        }
        _ => u,
    };
    let (netloc, tail) = match rest.strip_prefix("//") {
        Some(r) => {
            let end = r.find(['/', '?', '#']).unwrap_or(r.len());
            (&r[..end], &r[end..])
        }
        None => ("", rest),
    };
    let tail = tail.split('#').next().unwrap_or("");
    let (path, query) = match tail.find('?') {
        Some(i) => (&tail[..i], &tail[i + 1..]),
        None => (tail, ""),
    };
    let hostport = netloc.rsplit('@').next().unwrap_or("");
    let (host, port) = if let Some(end) = hostport.find(']') {
        (&hostport[1.min(hostport.len())..end], hostport[end + 1..].strip_prefix(':'))
    } else {
        match hostport.rfind(':') {
            Some(i) => (&hostport[..i], Some(&hostport[i + 1..])),
            None => (hostport, None),
        }
    };
    let mut host = host.to_lowercase();
    if let Some(h) = host.strip_prefix("www.") {
        host = h.to_string();
    }
    if let Some(p) = port.and_then(|p| p.parse::<u32>().ok()) {
        if p != 0 && p != 80 && p != 443 {
            host = format!("{host}:{p}");
        }
    }
    let path = path.trim_end_matches('/');
    let mut out = format!("https://{host}{path}");
    if !query.is_empty() {
        out.push('?');
        out.push_str(query);
    }
    out
}

fn load_model(dir: &Path, map: bool) -> Result<StaticModel> {
    if !map {
        return StaticModel::from_pretrained(dir, None, None, None);
    }
    let tokenizer = std::fs::read(dir.join("tokenizer.json")).context("tokenizer.json")?;
    let config = std::fs::read(dir.join("config.json")).context("config.json")?;
    let file = std::fs::File::open(dir.join("model.safetensors")).context("model.safetensors")?;
    // Safety: the model file is not modified while it is being read.
    let weights = unsafe { memmap2::Mmap::map(&file) }.context("mapping model.safetensors")?;
    StaticModel::from_bytes(tokenizer, &weights[..], config, None)
}

fn base_url(url: &str) -> &str {
    url.split('#').next().unwrap_or(url)
}

/// int8 row times float query.
///
/// Eight vector accumulators, so the additions of one row do not wait on each
/// other, folded pairwise at the end. The compiler's own vector code for the
/// plain loop spent as long adding its 32 partial sums one after another as
/// on the row itself.
#[cfg(target_arch = "aarch64")]
fn dot(row: &[i8], q: &[f32]) -> f32 {
    use std::arch::aarch64::*;
    let n = row.len().min(q.len());
    let blocks = n / 32 * 32;
    // SAFETY: every load reads 16 bytes or 4 floats that end at or before `blocks`, which is within both slices
    let mut sum = unsafe {
        let mut acc = [vdupq_n_f32(0.0); 8];
        let mut i = 0;
        while i < blocks {
            for half in 0..2 {
                let at = i + half * 16;
                let bytes = vld1q_s8(row.as_ptr().add(at));
                let (lo, hi) = (vmovl_s8(vget_low_s8(bytes)), vmovl_high_s8(bytes));
                let parts = [vmovl_s16(vget_low_s16(lo)), vmovl_high_s16(lo), vmovl_s16(vget_low_s16(hi)), vmovl_high_s16(hi)];
                for (j, part) in parts.into_iter().enumerate() {
                    let slot = &mut acc[half * 4 + j];
                    *slot = vfmaq_f32(*slot, vcvtq_f32_s32(part), vld1q_f32(q.as_ptr().add(at + j * 4)));
                }
            }
            i += 32;
        }
        let quarter = [vaddq_f32(acc[0], acc[1]), vaddq_f32(acc[2], acc[3]), vaddq_f32(acc[4], acc[5]), vaddq_f32(acc[6], acc[7])];
        vaddvq_f32(vaddq_f32(vaddq_f32(quarter[0], quarter[1]), vaddq_f32(quarter[2], quarter[3])))
    };
    for (a, b) in row[blocks..n].iter().zip(&q[blocks..n]) {
        sum += *a as f32 * *b;
    }
    sum
}

#[cfg(not(target_arch = "aarch64"))]
fn dot(row: &[i8], q: &[f32]) -> f32 {
    const LANES: usize = 32;
    let mut acc = [0.0f32; LANES];
    let mut r = row.chunks_exact(LANES);
    let mut v = q.chunks_exact(LANES);
    for (a, b) in (&mut r).zip(&mut v) {
        for i in 0..LANES {
            acc[i] += a[i] as f32 * b[i];
        }
    }
    let mut sum: f32 = acc.iter().sum();
    for (a, b) in r.remainder().iter().zip(v.remainder()) {
        sum += *a as f32 * *b;
    }
    sum
}

impl Engine {
    /// `map_model`: read the weights through a memory map instead of a heap
    /// buffer the size of the file, which the allocator keeps after the load.
    pub fn open(db: &Path, model_dir: Option<&Path>, map_model: bool) -> Result<Self> {
        let engine = Engine {
            db: db.to_path_buf(),
            model_dir: model_dir.map(Path::to_path_buf),
            map_model,
            text: Text::new(),
            pool: Mutex::new(Vec::new()),
            model: OnceLock::new(),
            sources: RwLock::new(None),
            vectors: RwLock::new(None),
            embeddings: Mutex::new(LruCache::new(NonZeroUsize::new(EMBEDDING_CACHE).unwrap())),
            rows: Mutex::new(RowCache { generation: -1, rows: LruCache::new(NonZeroUsize::new(ROW_CACHE).unwrap()) }),
            rank: Arc::new(rank::Shared::default()),
            phrase_counts: Mutex::new(PhraseCounts { generation: -1, counts: HashMap::new() }),
            fast_rank: std::env::var("CPU_PERF_FAST_RANK").map(|v| v != "0").unwrap_or(true),
            parallel_from: std::env::var("CPU_PERF_PARALLEL_FROM").ok().and_then(|v| v.parse().ok()).unwrap_or(PARALLEL_FROM),
        };
        let first = engine.connect()?;
        engine.pool.lock().unwrap().push(first);
        Ok(engine)
    }

    fn connect(&self) -> Result<Conn> {
        let con = Connection::open_with_flags(&self.db, OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX)
            .with_context(|| format!("opening {}", self.db.display()))?;
        con.busy_timeout(std::time::Duration::from_secs(30))?;
        con.set_prepared_statement_cache_capacity(64);
        let ranked = self.fast_rank && rank::register(&con, &self.rank);
        Ok(Conn { con, vocab: false, ranked })
    }

    /// Callers bound how many run at once; the pool never holds more
    /// connections than that.
    fn with_conn<R>(&self, f: impl FnOnce(&mut Conn) -> R) -> R {
        let taken = self.pool.lock().unwrap().pop();
        let mut conn = match taken {
            Some(c) => c,
            None => self.connect().expect("open library"),
        };
        let out = f(&mut conn);
        self.pool.lock().unwrap().push(conn);
        out
    }

    pub fn connections(&self) -> usize {
        self.pool.lock().unwrap().len()
    }

    // ----- the model -----------------------------------------------------------

    /// Loaded on first use and shared; None for keyword-only search.
    pub fn model(&self) -> Option<&StaticModel> {
        self.model
            .get_or_init(|| {
                let dir = self.model_dir.as_ref()?;
                match load_model(dir, self.map_model) {
                    Ok(m) => Some(m),
                    Err(e) => {
                        eprintln!("semantic search unavailable ({e:#}); using keyword search only");
                        None
                    }
                }
            })
            .as_ref()
    }

    pub fn semantic_ready(&self) -> bool {
        matches!(self.model.get(), Some(Some(_)))
    }

    pub fn semantic_configured(&self) -> bool {
        self.model_dir.is_some()
    }

    /// Unit-length query embedding, cached (`Retriever._embed`).
    pub fn embed(&self, model: &StaticModel, query: &str) -> Arc<Vec<f32>> {
        if let Some(hit) = self.embeddings.lock().unwrap().get(query) {
            return hit.clone();
        }
        let mut v = model.encode_single(query);
        let norm = v.iter().map(|x| x * x).sum::<f32>().sqrt();
        if norm != 0.0 {
            v.iter_mut().for_each(|x| *x /= norm);
        }
        let v = Arc::new(v);
        self.embeddings.lock().unwrap().put(query.to_string(), v.clone());
        v
    }

    // ----- store reads ----------------------------------------------------------

    fn meta(c: &Conn, key: &str) -> Option<String> {
        c.con
            .prepare_cached("SELECT value FROM meta WHERE key=?")
            .and_then(|mut s| s.query_row([key], |r| r.get::<_, Option<String>>(0)))
            .ok()
            .flatten()
    }

    /// Source metadata and the passage count, cached per library generation.
    fn source_maps(&self, c: &Conn) -> Arc<SourceMaps> {
        let generation = Self::meta(c, "gen").and_then(|g| g.parse().ok()).unwrap_or(0);
        if let Some(m) = self.sources.read().unwrap().as_ref() {
            if m.generation == generation {
                return m.clone();
            }
        }
        let mut by_id = HashMap::new();
        let mut by_url = HashMap::new();
        let mut stmt = c.con.prepare("SELECT id, url, status, chunks, sections FROM sources ORDER BY id").expect("sources");
        let rows = stmt
            .query_map([], |r| {
                Ok((
                    r.get::<_, String>(1)?,
                    Source {
                        id: r.get(0)?,
                        ok: r.get::<_, String>(2)? == "ok",
                        chunks: r.get::<_, Option<i64>>(3)?.unwrap_or(0),
                        sections: json_list(r.get(4)?),
                    },
                ))
            })
            .expect("sources");
        for (url, s) in rows.flatten() {
            let s = Arc::new(s);
            by_id.insert(s.id, s.clone());
            by_url.insert(url, s);
        }
        let chunk_count = c.con.query_row("SELECT COUNT(*) FROM chunks", [], |r| r.get(0)).unwrap_or(0);
        let maps = Arc::new(SourceMaps { generation, chunk_count, by_id, by_url });
        *self.sources.write().unwrap() = Some(maps.clone());
        maps
    }

    /// (indexed sources, all sources, passages) for the status line.
    pub fn coverage(&self) -> (usize, usize, i64) {
        let maps = self.with_conn(|c| self.source_maps(c));
        (maps.by_id.values().filter(|s| s.ok && s.chunks > 0).count(), maps.by_id.len(), maps.chunk_count)
    }

    /// Every stored vector as one int8 matrix (`Store.vector_matrix`): reloaded
    /// when vec_epoch moves (vectors deleted or backfilled), and extended with
    /// newly stored passages at most once a second. Unlike the Python store, a
    /// full reload is not rate-limited.
    fn vector_matrix(&self, c: &Conn) -> Option<Arc<Vectors>> {
        let epoch = Self::meta(c, "vec_epoch").unwrap_or_else(|| "0".into());
        let current = self.vectors.read().unwrap().clone();
        if let Some(v) = current.filter(|v| v.epoch == epoch) {
            {
                let mut checked = v.checked.lock().unwrap();
                if checked.elapsed() < APPEND_CHECK {
                    return Some(v.clone());
                }
                *checked = Instant::now();
            }
            let (ids, mat, _) = read_vectors(c, v.ids.last().copied(), v.dim)?;
            if ids.is_empty() {
                return Some(v);
            }
            let mut all_ids = v.ids.clone();
            let mut all = v.mat.clone();
            all_ids.extend(ids);
            all.extend(mat);
            let grown = Arc::new(Vectors { epoch, ids: all_ids, mat: all, dim: v.dim, checked: Mutex::new(Instant::now()) });
            *self.vectors.write().unwrap() = Some(grown.clone());
            return Some(grown);
        }
        let mut slot = self.vectors.write().unwrap();
        if let Some(v) = slot.as_ref() {
            if v.epoch == epoch {
                return Some(v.clone());
            }
        }
        let (ids, mut mat, dim) = read_vectors(c, None, 0)?;
        if ids.is_empty() {
            *slot = None;
            return None;
        }
        mat.shrink_to_fit();
        let v = Arc::new(Vectors { epoch, ids, mat, dim, checked: Mutex::new(Instant::now()) });
        *slot = Some(v.clone());
        Some(v)
    }

    /// The passage lengths `bm25_lens` reads, reloaded when the library changes.
    fn doc_lens(&self, c: &Conn, generation: i64) {
        if !c.ranked || self.rank.lens.read().unwrap().as_ref().is_some_and(|l| l.generation == generation) {
            return;
        }
        let mut slot = self.rank.lens.write().unwrap();
        if !slot.as_ref().is_some_and(|l| l.generation == generation) {
            *slot = rank::DocLens::load(&c.con, generation).map(Arc::new);
        }
    }

    /// The MATCH expression for these phrases and, for `bm25_lens`, the number
    /// of passages containing each: what `bm25` recounts on every query.
    fn fts(&self, c: &Conn, generation: i64, parts: &[String]) -> Fts {
        let expr = parts.join(" OR ");
        if !c.ranked || parts.is_empty() {
            return Fts { expr, counts: None };
        }
        let mut found: Vec<Option<i64>> = {
            let mut cache = self.phrase_counts.lock().unwrap();
            if cache.generation != generation {
                cache.counts.clear();
                cache.generation = generation;
            }
            parts.iter().map(|p| cache.counts.get(p).copied()).collect()
        };
        let mut fresh: Vec<(String, i64)> = Vec::new();
        for (part, slot) in parts.iter().zip(found.iter_mut()) {
            if slot.is_none() {
                let n = c.con.prepare_cached("SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH ?").and_then(|mut s| s.query_row([part], |r| r.get::<_, i64>(0)));
                let Ok(n) = n else { return Fts { expr, counts: None } };
                *slot = Some(n);
                fresh.push((part.clone(), n));
            }
        }
        if !fresh.is_empty() {
            let mut cache = self.phrase_counts.lock().unwrap();
            if cache.generation == generation {
                if cache.counts.len() + fresh.len() > PHRASE_COUNTS {
                    cache.counts.clear();
                }
                cache.counts.extend(fresh);
            }
        }
        let counts = found.iter().flat_map(|n| n.unwrap_or(0).to_ne_bytes()).collect();
        Fts { expr, counts: Some(counts) }
    }

    fn fts_query(c: &Conn, q: &Fts, limit: usize, span: Option<(i64, i64)>, source_ids: Option<&[i64]>) -> Vec<(i64, f64)> {
        if q.expr.is_empty() {
            return vec![];
        }
        if q.counts.is_some() {
            if let Ok(hits) = Self::fts_run(c, q, true, limit, span, source_ids) {
                return hits;
            }
        }
        Self::fts_run(c, q, false, limit, span, source_ids).unwrap_or_default()
    }

    fn fts_run(c: &Conn, q: &Fts, fast: bool, limit: usize, span: Option<(i64, i64)>, source_ids: Option<&[i64]>) -> rusqlite::Result<Vec<(i64, f64)>> {
        let mut args: Vec<Value> = Vec::new();
        let mut sql = if fast {
            args.push(Value::Blob(q.counts.clone().unwrap_or_default()));
            String::from("SELECT rowid, bm25_lens(chunks_fts, ?) AS s FROM chunks_fts WHERE chunks_fts MATCH ?")
        } else {
            String::from("SELECT rowid, bm25(chunks_fts) AS s FROM chunks_fts WHERE chunks_fts MATCH ?")
        };
        args.push(Value::Text(q.expr.clone()));
        if let Some((lo, hi)) = span {
            sql.push_str(" AND rowid BETWEEN ? AND ?");
            args.push(Value::Integer(lo));
            args.push(Value::Integer(hi));
        }
        if let Some(ids) = source_ids {
            if ids.is_empty() {
                return Ok(vec![]);
            }
            let marks = vec!["?"; ids.len()].join(",");
            sql.push_str(&format!(" AND rowid IN (SELECT id FROM chunks WHERE source_id IN ({marks}))"));
            args.extend(ids.iter().map(|i| Value::Integer(*i)));
        }
        sql.push_str(" ORDER BY s LIMIT ?");
        args.push(Value::Integer(limit as i64));
        let mut stmt = c.con.prepare_cached(&sql)?;
        let rows = stmt.query_map(params_from_iter(args.iter()), |r| Ok((r.get::<_, i64>(0)?, -r.get::<_, f64>(1)?)))?;
        rows.collect()
    }

    /// Every score `bm25_lens` gives for a question's two keyword queries, next
    /// to `bm25`'s: (rows compared, rows whose two doubles differ).
    pub fn rank_check(&self, query: &str) -> (usize, usize) {
        self.with_conn(|c| {
            let maps = self.source_maps(c);
            let plan = self.plan_in(c, &maps, query);
            self.doc_lens(c, maps.generation);
            let (mut rows, mut differ) = (0, 0);
            for parts in [plan.primary_parts(), plan.expansion_parts()] {
                let q = self.fts(c, maps.generation, &parts);
                let Some(counts) = q.counts else { continue };
                let run = || -> rusqlite::Result<Vec<(f64, f64)>> {
                    let mut stmt = c.con.prepare_cached("SELECT bm25(chunks_fts), bm25_lens(chunks_fts, ?) FROM chunks_fts WHERE chunks_fts MATCH ?")?;
                    stmt.query_map((counts, &q.expr), |r| Ok((r.get(0)?, r.get(1)?)))?.collect()
                };
                match run() {
                    Ok(pairs) => {
                        rows += pairs.len();
                        differ += pairs.iter().filter(|(a, b)| a.to_bits() != b.to_bits()).count();
                    }
                    Err(e) => {
                        eprintln!("rank-check: {e}");
                        differ += 1;
                    }
                }
            }
            (rows, differ)
        })
    }

    /// How many passages contain each term, from FTS5's own vocabulary.
    fn term_df(c: &mut Conn, terms: &[String]) -> HashMap<String, i64> {
        if terms.is_empty() {
            return HashMap::new();
        }
        if !c.vocab {
            let made = c.con.execute_batch("CREATE VIRTUAL TABLE IF NOT EXISTS temp.chunks_vocab USING fts5vocab(main, chunks_fts, row)");
            if made.is_err() {
                return HashMap::new();
            }
            c.vocab = true;
        }
        let marks = vec!["?"; terms.len()].join(",");
        let sql = format!("SELECT term, doc FROM temp.chunks_vocab WHERE term IN ({marks})");
        let run = || -> rusqlite::Result<HashMap<String, i64>> {
            let mut stmt = c.con.prepare_cached(&sql)?;
            let rows = stmt.query_map(params_from_iter(terms.iter()), |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?;
            rows.collect()
        };
        run().unwrap_or_default()
    }

    fn chunk_span(c: &Conn, source_id: i64) -> Option<(i64, i64)> {
        c.con
            .prepare_cached("SELECT MIN(id), MAX(id) FROM chunks WHERE source_id=?")
            .and_then(|mut s| s.query_row([source_id], |r| Ok((r.get::<_, Option<i64>>(0)?, r.get::<_, Option<i64>>(1)?))))
            .ok()
            .and_then(|(lo, hi)| Some((lo?, hi?)))
    }

    fn chunk_rows(&self, c: &Conn, generation: i64, ids: &[i64]) -> HashMap<i64, Arc<Row>> {
        let mut out: HashMap<i64, Arc<Row>> = HashMap::with_capacity(ids.len());
        let mut missing: Vec<i64> = Vec::new();
        {
            let mut cache = self.rows.lock().unwrap();
            if cache.generation != generation {
                cache.rows.clear();
                cache.generation = generation;
            }
            for id in ids {
                match cache.rows.get(id) {
                    Some(row) => {
                        out.insert(*id, row.clone());
                    }
                    None => missing.push(*id),
                }
            }
        }
        if missing.is_empty() {
            return out;
        }
        let marks = vec!["?"; missing.len()].join(",");
        let sql = format!(
            "SELECT c.id, c.page, c.heading, c.text, s.url, s.doc_url, s.title, s.kind, s.entry_ids, s.sections, f.norm \
             FROM chunks c JOIN sources s ON s.id=c.source_id LEFT JOIN chunks_fts f ON f.rowid=c.id WHERE c.id IN ({marks})"
        );
        let run = || -> rusqlite::Result<Vec<(i64, Row)>> {
            let mut stmt = c.con.prepare(&sql)?;
            let rows = stmt.query_map(params_from_iter(missing.iter()), |r| {
                let text: String = r.get(3)?;
                let kind: Option<String> = r.get(7)?;
                let norm = r.get::<_, Option<String>>(10)?.unwrap_or_default();
                let mut tokens: Vec<u64> = norm.split_whitespace().map(fnv).collect();
                tokens.sort_unstable();
                tokens.dedup();
                Ok((
                    r.get::<_, i64>(0)?,
                    Row {
                        page: r.get(1)?,
                        heading: r.get(2)?,
                        is_table: kind.as_deref() == Some("xlsx") || text.matches(" | ").count() > 12,
                        text,
                        url: r.get(4)?,
                        doc_url: r.get(5)?,
                        title: r.get(6)?,
                        kind,
                        entry_ids: json_list(r.get(8)?),
                        sections: json_list(r.get(9)?),
                        seq: format!(" {norm} "),
                        tokens,
                    },
                ))
            })?;
            rows.collect()
        };
        let fresh = run().unwrap_or_default();
        let mut cache = self.rows.lock().unwrap();
        let keep = cache.generation == generation;
        for (id, row) in fresh {
            let row = Arc::new(row);
            if keep {
                cache.rows.put(id, row.clone());
            }
            out.insert(id, row);
        }
        out
    }

    // ----- the query ------------------------------------------------------------

    pub fn plan(&self, query: &str) -> Plan {
        self.with_conn(|c| {
            let maps = self.source_maps(c);
            self.plan_in(c, &maps, query)
        })
    }

    fn plan_in(&self, c: &mut Conn, maps: &SourceMaps, query: &str) -> Plan {
        let t = &self.text;
        let qtoks = t.tokens(query);
        let mut primary: Vec<String> = Vec::new();
        for tok in &qtoks {
            if !primary.contains(tok) {
                primary.push(tok.clone());
            }
        }
        let mut dropped: Vec<String> = Vec::new();
        if primary.len() > 1 {
            let df = Self::term_df(c, &primary);
            let n = maps.chunk_count.max(1) as f64;
            let count = |term: &String| df.get(term).copied().unwrap_or(0);
            let present: Vec<&String> = primary.iter().filter(|x| count(x) > 0).collect();
            let rare: Vec<&String> = present.iter().copied().filter(|x| count(x) as f64 / n <= COMMON_SHARE).collect();
            if !rare.is_empty() && rare.len() < present.len() {
                dropped = present.iter().filter(|x| !rare.contains(x)).map(|x| (*x).clone()).collect();
                primary.retain(|x| !dropped.contains(x));
            }
            if primary.len() > MAX_TERMS {
                let mut by_df: Vec<&String> = primary.iter().collect();
                by_df.sort_by_key(|x| count(x)); // stable, like sorted()
                let keep: HashSet<String> = by_df.into_iter().take(MAX_TERMS).cloned().collect();
                dropped.extend(primary.iter().filter(|x| !keep.contains(*x)).cloned());
                primary.retain(|x| keep.contains(x));
            }
        }
        let mut expansions: Vec<Phrase> = Vec::new();
        let mut concepts: Vec<Vec<Phrase>> = Vec::new();
        let mut in_phrase: HashSet<&str> = HashSet::new();
        for size in [3usize, 2, 1] {
            if qtoks.len() < size {
                continue;
            }
            for i in 0..=(qtoks.len() - size) {
                let phrase = &qtoks[i..i + size];
                let Some(exps) = t.synonyms.get(phrase) else { continue };
                for exp in exps {
                    if !expansions.contains(exp) && !(exp.len() == 1 && primary.contains(&exp[0])) {
                        expansions.push(exp.clone());
                    }
                }
                if !exps.is_empty() && !phrase.iter().any(|p| in_phrase.contains(p.as_str())) {
                    let mut concept = vec![phrase.to_vec()];
                    concept.extend(exps.iter().cloned());
                    concepts.push(concept);
                    in_phrase.extend(phrase.iter().map(String::as_str));
                }
            }
        }
        for term in &primary {
            if !in_phrase.contains(term.as_str()) && term.len() >= 3 {
                concepts.push(vec![vec![term.clone()]]);
            }
        }
        let mut stems: Vec<String> = Vec::new();
        for term in &primary {
            if Text::is_alpha(term) {
                let s = format!("{STEM_PREFIX}{}", t.stem(term));
                if !stems.contains(&s) {
                    stems.push(s);
                }
            }
        }
        expansions.truncate(32);
        stems.truncate(MAX_TERMS);
        let domain = concepts.iter().filter(|c| c.len() > 1).cloned().collect();
        Plan { primary, expansions, stems, identifiers: t.identifiers(query), dropped, concepts, domain }
    }

    /// `_passes`: does a passage carry the question rather than a stray word of it?
    fn passes(&self, concepts: &[(Vec<Alt>, bool)], row: &Row) -> bool {
        let n = concepts.len();
        if n == 0 {
            return true;
        }
        // a hash match is confirmed against the text, so a collision cannot count as a word
        let has = |w: &Word| row.tokens.binary_search(&w.hash).is_ok() && row.seq.contains(w.spaced.as_str());
        let mut covered = 0usize;
        let mut has_domain = false;
        let mut domain_covered = false;
        for (alts, is_domain) in concepts {
            let hit = alts.iter().any(|a| match a {
                Alt::Word(w, stem) => has(w) || has(stem),
                Alt::Phrase(p) => row.seq.contains(p.as_str()),
            });
            has_domain |= *is_domain;
            if hit {
                covered += 1;
                domain_covered |= *is_domain;
            }
        }
        if has_domain && !domain_covered {
            return false;
        }
        covered >= if n <= 2 { 1 } else { 2 }
    }

    /// Search with this engine's own model (the daemon).
    pub fn search(&self, query: &str, opts: &SearchOpts, semantic: bool) -> (Vec<Passage>, Meta) {
        let q = if semantic { self.model().map(|m| self.embed(m, query)) } else { None };
        self.with_conn(|c| self.search_in(c, query, opts, q.as_ref().map(|v| v.as_slice())))
    }

    /// Search with a query embedding the caller computed (the Python
    /// extension, where the server owns the model), or None for keyword only.
    pub fn search_with_vector(&self, query: &str, opts: &SearchOpts, qvec: Option<&[f32]>) -> (Vec<Passage>, Meta) {
        self.with_conn(|c| self.search_in(c, query, opts, qvec))
    }

    fn search_in(&self, c: &mut Conn, query: &str, opts: &SearchOpts, qvec: Option<&[f32]>) -> (Vec<Passage>, Meta) {
        let t0 = Instant::now();
        let maps = self.source_maps(c);
        let plan = self.plan_in(c, &maps, query);
        let mut lap = Lap(t0);
        lap.mark(0);
        SEARCHES.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let mut meta = Meta { dropped_terms: plan.dropped.clone(), semantic_enabled: qvec.is_some(), ..Meta::default() };
        let took = |t0: Instant| (t0.elapsed().as_secs_f64() * 100_000.0).round() / 100.0;

        let mut candidates = opts.candidates;
        let mut span: Option<(i64, i64)> = None;
        let mut source_ids: Option<Vec<i64>> = None;
        let sections: HashSet<i64> = opts.sections.iter().copied().collect();
        if let Some(url) = opts.source_url.as_deref() {
            span = maps.by_url.get(base_url(url)).and_then(|s| Self::chunk_span(c, s.id));
            if span.is_none() {
                meta.took_ms = took(t0);
                return (vec![], meta);
            }
            candidates = candidates.max(opts.limit * 4);
        } else if !sections.is_empty() {
            source_ids = Some(maps.by_id.values().filter(|s| s.sections.iter().any(|x| sections.contains(x))).map(|s| s.id).collect());
        }

        // insertion-ordered, as the Python dict is
        let mut order: Vec<i64> = Vec::new();
        let mut ranks: HashMap<i64, f64> = HashMap::new();
        let mut signals: HashMap<i64, Vec<&'static str>> = HashMap::new();
        let mut semantic_rank: HashMap<i64, usize> = HashMap::new();
        let mut fuse = |hits: &[(i64, f64)], weight: f64, label: &'static str| {
            for (rank, (cid, _)) in hits.iter().enumerate() {
                let slot = ranks.entry(*cid).or_insert_with(|| {
                    order.push(*cid);
                    0.0
                });
                *slot += weight / (RRF_K + rank as f64 + 1.0);
                let s = signals.entry(*cid).or_default();
                if !s.contains(&label) {
                    s.push(label);
                }
                if label == "semantic" {
                    semantic_rank.insert(*cid, rank);
                }
            }
        };

        // The keyword query, the expansion query and the vector scan do not
        // depend on one another. On a library large enough for them to cost
        // more than a hand-off, they run side by side: the keyword query on
        // this search's connection, the expansion query on a second one.
        self.doc_lens(c, maps.generation);
        let primary_expr = self.fts(c, maps.generation, &plan.primary_parts());
        let expansion_expr = self.fts(c, maps.generation, &plan.expansion_parts());
        let vectors = if qvec.is_some() { self.vector_matrix(c) } else { None };
        let ids = source_ids.as_deref();
        let semantic = || -> Option<(Vec<(i64, f64)>, usize)> {
            let (q, v) = (qvec?, vectors.as_ref()?);
            if q.len() != v.dim {
                return None;
            }
            let (lo, hi) = match span {
                Some((a, b)) => (v.ids.partition_point(|x| *x < a), v.ids.partition_point(|x| *x <= b)),
                None => (0, v.ids.len()),
            };
            let n = hi - lo;
            if n == 0 {
                return None;
            }
            let sims: Vec<f32> = (lo..hi).map(|i| dot(&v.mat[i * v.dim..(i + 1) * v.dim], q) / 127.0).collect();
            let k = (if ids.is_none() { candidates } else { candidates * 4 }).min(n);
            let cmp = |a: &u32, b: &u32| sims[*b as usize].total_cmp(&sims[*a as usize]).then(a.cmp(b));
            let mut top: Vec<u32> = (0..n as u32).collect();
            if k < n {
                top.select_nth_unstable_by(k - 1, cmp);
                top.truncate(k);
            }
            top.sort_unstable_by(cmp);
            Some((top.iter().map(|i| (v.ids[lo + *i as usize], 0.0)).collect(), k))
        };
        let (primary_hits, expansion_hits, semantic_hits) = if maps.chunk_count >= self.parallel_from {
            let own = SendRef(c);
            let expr = &primary_expr;
            let (primary, (expansion, sem)) = rayon::join(
                move || Self::fts_query(own.get(), expr, candidates, span, ids),
                || rayon::join(|| self.with_conn(|c2| Self::fts_query(c2, &expansion_expr, candidates, span, ids)), semantic),
            );
            (primary, expansion, sem)
        } else {
            let primary = Self::fts_query(c, &primary_expr, candidates, span, ids);
            lap.mark(1);
            let expansion = Self::fts_query(c, &expansion_expr, candidates, span, ids);
            lap.mark(2);
            (primary, expansion, semantic())
        };
        fuse(&primary_hits, 1.0, "keyword");
        meta.keyword = primary_hits.len();
        let best_keyword = primary_hits.first().map(|h| h.1).unwrap_or(0.0);
        fuse(&expansion_hits, EXPANSION_WEIGHT, "expansion");
        if let Some((hits, k)) = semantic_hits {
            fuse(&hits, 1.0, "semantic");
            meta.semantic = k;
        }

        lap.mark(3);
        // the sources the list itself chose for this topic go first, when they answer
        let mut preferred: Vec<i64> = Vec::new();
        if !opts.prefer_urls.is_empty() && opts.source_url.is_none() {
            for url in &opts.prefer_urls {
                let span_u = maps.by_url.get(base_url(url)).and_then(|s| Self::chunk_span(c, s.id));
                let Some(span_u) = span_u else {
                    meta.unfetched.push(url.clone());
                    continue;
                };
                let hits = Self::fts_query(c, &primary_expr, 1, Some(span_u), None);
                if let Some((cid, score)) = hits.first() {
                    if *score >= PREFER_FLOOR * best_keyword {
                        preferred.push(*cid);
                    }
                }
            }
        }

        let mut wanted: Vec<i64> = preferred.clone();
        wanted.extend(order.iter().filter(|cid| !preferred.contains(cid)));
        lap.mark(4);
        let rows = self.chunk_rows(c, maps.generation, &wanted);
        lap.mark(5);
        let boost_keys: HashSet<String> = opts.boost_urls.iter().map(|u| url_key(u)).collect();
        let check = opts.source_url.is_none();
        let concepts: Vec<(Vec<Alt>, bool)> = plan
            .concepts
            .iter()
            .map(|concept| {
                let alts = concept
                    .iter()
                    .map(|alt| match alt.as_slice() {
                        [w] => Alt::Word(Word::new(w), Word::new(&format!("{STEM_PREFIX}{}", self.text.stem(w)))),
                        many => Alt::Phrase(format!(" {} ", many.join(" "))),
                    })
                    .collect();
                (alts, concept.len() > 1)
            })
            .collect();

        let mut scored: Vec<(f64, i64)> = Vec::new();
        for cid in &order {
            let Some(row) = rows.get(cid) else { continue };
            if preferred.contains(cid) {
                continue;
            }
            let exact = !plan.identifiers.is_empty() && {
                let folded = normalise_case(&row.text);
                plan.identifiers.iter().any(|i| folded.contains(i.as_str()))
            };
            if check && !exact && semantic_rank.get(cid).copied().unwrap_or(SEMANTIC_TRUST) >= SEMANTIC_TRUST {
                if !self.passes(&concepts, row) {
                    meta.below_floor += 1;
                    continue;
                }
            }
            if let (Some(_), Some((lo, hi))) = (opts.source_url.as_ref(), span) {
                if !(lo <= *cid && *cid <= hi) {
                    continue;
                }
            }
            if !sections.is_empty() && !row.sections.iter().any(|x| sections.contains(x)) {
                continue;
            }
            if opts.listed_only && row.entry_ids.is_empty() {
                continue;
            }
            let mut score = ranks[cid];
            if row.is_table && !exact {
                score *= TABLE_PRIOR;
            }
            if !boost_keys.is_empty() && boost_keys.contains(&url_key(&row.url)) {
                score *= LIST_BOOST;
                signals.entry(*cid).or_default().push("listed-for-topic");
            }
            scored.push((score, *cid));
        }
        scored.sort_by(|a, b| b.0.total_cmp(&a.0).then(b.1.cmp(&a.1)));
        lap.mark(6);

        let mut out: Vec<Passage> = Vec::new();
        let mut per: HashMap<String, usize> = HashMap::new();
        let make = |cid: i64, score: f64, extra: Option<&'static str>| -> Passage {
            let mut sig: Vec<String> = signals.get(&cid).map(|s| s.iter().map(|x| x.to_string()).collect()).unwrap_or_default();
            if let Some(e) = extra {
                sig.push(e.to_string());
            }
            sig.sort();
            sig.dedup();
            passage(cid, &rows[&cid], score, sig)
        };
        for cid in &preferred {
            if rows.contains_key(cid) && out.len() < opts.limit {
                *per.entry(rows[cid].url.clone()).or_insert(0) += 1;
                out.push(make(*cid, ranks.get(cid).copied().unwrap_or(0.0), Some("listed-first")));
            }
        }
        for (score, cid) in &scored {
            if out.len() >= opts.limit {
                break;
            }
            if per.get(&rows[cid].url).copied().unwrap_or(0) >= opts.per_source {
                continue;
            }
            *per.entry(rows[cid].url.clone()).or_insert(0) += 1;
            out.push(make(*cid, *score, None));
        }
        lap.mark(7);
        meta.took_ms = took(t0);
        (out, meta)
    }

    /// Does this port index text the way the library was built? Recomputes the
    /// FTS form of every passage and compares it with what the library holds.
    pub fn check_index_form(&self) -> (usize, usize, Vec<i64>) {
        self.with_conn(|c| {
            let mut stmt = c
                .con
                .prepare("SELECT c.id, c.heading, c.text, f.norm FROM chunks c JOIN chunks_fts f ON f.rowid=c.id ORDER BY c.id")
                .expect("chunks");
            let mut rows = stmt.query([]).expect("chunks");
            let (mut total, mut bad, mut examples) = (0usize, 0usize, Vec::new());
            while let Ok(Some(r)) = rows.next() {
                let id: i64 = r.get(0).unwrap();
                let heading: Option<String> = r.get(1).unwrap();
                let text: String = r.get(2).unwrap();
                let norm: String = r.get(3).unwrap();
                total += 1;
                if self.text.index_form(&format!("{} {}", heading.unwrap_or_default(), text)) != norm {
                    bad += 1;
                    if examples.len() < 5 {
                        examples.push(id);
                    }
                }
            }
            (total, bad, examples)
        })
    }
}

struct Word {
    hash: u64,
    spaced: String,
}

impl Word {
    fn new(word: &str) -> Self {
        Word { hash: fnv(word), spaced: format!(" {word} ") }
    }
}

/// This search's own connection, lent to one other thread for one query
/// while this thread waits for it. A connection may move between threads; it
/// may not be used by two at once, and it is not.
struct SendRef<'a>(&'a Conn);
unsafe impl Send for SendRef<'_> {}
impl<'a> SendRef<'a> {
    fn get(&self) -> &'a Conn {
        self.0
    }
}

enum Alt {
    Word(Word, Word),
    Phrase(String),
}

/// `str.casefold()` for the identifier test, with the same caveat as `normalise`.
fn normalise_case(text: &str) -> String {
    let lower = text.to_lowercase();
    if lower.contains('ß') { lower.replace('ß', "ss") } else { lower }
}

fn passage(cid: i64, row: &Row, score: f64, signals: Vec<String>) -> Passage {
    let url = row.doc_url.as_deref().filter(|u| !u.is_empty()).unwrap_or(&row.url);
    let paged = row.page.filter(|p| *p != 0);
    let cite_url = match paged {
        Some(p) if row.kind.as_deref() == Some("pdf") || url.to_lowercase().ends_with(".pdf") => format!("{url}#page={p}"),
        _ => row.url.clone(),
    };
    Passage {
        id: cid,
        source_url: row.url.clone(),
        doc_url: row.doc_url.clone(),
        title: row.title.clone().filter(|t| !t.is_empty()).unwrap_or_else(|| row.url.clone()),
        kind: row.kind.clone(),
        page: row.page,
        heading: row.heading.clone(),
        text: clean_text(&row.text),
        score: (score * 1_000_000.0).round() / 1000.0,
        entry_ids: row.entry_ids.clone(),
        sections: row.sections.clone(),
        signals,
        cite_url,
    }
}
