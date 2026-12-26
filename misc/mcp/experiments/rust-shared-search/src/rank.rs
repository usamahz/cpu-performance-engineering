//! BM25 exactly as FTS5's `bm25()` computes it, without the two things that
//! made it the hot spot of a search:
//!
//! - `bm25()` reads each matching passage's length from the `_docsize` table,
//!   one B-tree lookup per row. Here the lengths sit in one array, loaded once
//!   per library generation.
//! - `bm25()` walks every phrase's full match list once more per query, to
//!   count the passages containing it. Here the caller passes those counts,
//!   which it caches per generation.
//!
//! The arithmetic is copied from `fts5Bm25Function`, in the same order, so the
//! scores are the same doubles. A row the array does not know is read the way
//! `bm25()` reads it.

use rusqlite::{Connection, ffi};
use std::ffi::{c_int, c_void};
use std::sync::{Arc, RwLock};

pub const FUNCTION: &str = "bm25_lens";
const UNKNOWN: u32 = u32::MAX;

/// Token count of every passage, by rowid.
pub struct DocLens {
    pub generation: i64,
    base: i64,
    len: Vec<u32>,
}

impl DocLens {
    pub fn load(con: &Connection, generation: i64) -> Option<Self> {
        let mut stmt = con.prepare("SELECT id, sz FROM chunks_fts_docsize ORDER BY id").ok()?;
        let rows: Vec<(i64, Vec<u8>)> = stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?))).ok()?.collect::<Result<_, _>>().ok()?;
        let (first, last) = (rows.first()?.0, rows.last()?.0);
        let span = (last - first + 1) as usize;
        if span > rows.len() * 8 + 1024 {
            return None; // ids too sparse for a flat array
        }
        let mut len = vec![UNKNOWN; span];
        for (id, sz) in rows {
            if let Some(n) = varint(&sz) {
                len[(id - first) as usize] = n;
            }
        }
        Some(DocLens { generation, base: first, len })
    }

    fn get(&self, rowid: i64) -> Option<u32> {
        let i = rowid.checked_sub(self.base)?;
        let n = *self.len.get(usize::try_from(i).ok()?)?;
        (n != UNKNOWN).then_some(n)
    }

    pub fn bytes(&self) -> usize {
        self.len.len() * 4
    }
}

/// The one SQLite varint a single-column table stores per row; None for anything else.
fn varint(b: &[u8]) -> Option<u32> {
    let mut v: u64 = 0;
    for (i, x) in b.iter().enumerate() {
        if i == 8 {
            return None;
        }
        v = (v << 7) | (*x & 0x7f) as u64;
        if *x & 0x80 == 0 {
            return (i + 1 == b.len() && v < UNKNOWN as u64).then_some(v as u32);
        }
    }
    None
}

#[derive(Default)]
pub struct Shared {
    pub lens: RwLock<Option<Arc<DocLens>>>,
}

/// What one query keeps between rows.
struct Query {
    lens: Option<Arc<DocLens>>,
    avgdl: f64,
    idf: Vec<f64>,
    freq: Vec<f64>,
}

unsafe extern "C" fn free_query(p: *mut c_void) {
    drop(unsafe { Box::from_raw(p as *mut Query) });
}

unsafe extern "C" fn free_shared(p: *mut c_void) {
    drop(unsafe { Arc::from_raw(p as *const Shared) });
}

unsafe fn begin(api: &ffi::Fts5ExtensionApi, fts: *mut ffi::Fts5Context, nval: c_int, vals: *mut *mut ffi::sqlite3_value) -> Result<*mut Query, c_int> {
    unsafe {
        let phrases = api.xPhraseCount.unwrap()(fts) as usize;
        if nval != 1 {
            return Err(ffi::SQLITE_MISUSE);
        }
        let blob = ffi::sqlite3_value_blob(*vals) as *const u8;
        let bytes = ffi::sqlite3_value_bytes(*vals) as usize;
        if bytes != phrases * 8 || (bytes > 0 && blob.is_null()) {
            return Err(ffi::SQLITE_MISMATCH);
        }
        let (mut rows, mut tokens): (i64, i64) = (0, 0);
        let rc = api.xRowCount.unwrap()(fts, &mut rows);
        if rc != ffi::SQLITE_OK {
            return Err(rc);
        }
        let rc = api.xColumnTotalSize.unwrap()(fts, -1, &mut tokens);
        if rc != ffi::SQLITE_OK {
            return Err(rc);
        }
        let mut idf = Vec::with_capacity(phrases);
        for i in 0..phrases {
            let hit = i64::from_ne_bytes(std::slice::from_raw_parts(blob.add(i * 8), 8).try_into().unwrap());
            let v = (((rows - hit) as f64 + 0.5) / (hit as f64 + 0.5)).ln();
            idf.push(if v <= 0.0 { 1e-6 } else { v });
        }
        let shared = &*(api.xUserData.unwrap()(fts) as *const Shared);
        let lens = shared.lens.read().unwrap().clone();
        let q = Box::into_raw(Box::new(Query { lens, avgdl: tokens as f64 / rows as f64, idf, freq: vec![0.0; phrases] }));
        // on failure SQLite has already called free_query
        match api.xSetAuxdata.unwrap()(fts, q as *mut c_void, Some(free_query)) {
            ffi::SQLITE_OK => Ok(q),
            rc => Err(rc),
        }
    }
}

unsafe extern "C" fn bm25_lens(api: *const ffi::Fts5ExtensionApi, fts: *mut ffi::Fts5Context, ctx: *mut ffi::sqlite3_context, nval: c_int, vals: *mut *mut ffi::sqlite3_value) {
    const K1: f64 = 1.2;
    const B: f64 = 0.75;
    unsafe {
        let api = &*api;
        let mut q = api.xGetAuxdata.unwrap()(fts, 0) as *mut Query;
        if q.is_null() {
            q = match begin(api, fts, nval, vals) {
                Ok(q) => q,
                Err(rc) => return ffi::sqlite3_result_error_code(ctx, rc),
            };
        }
        let q = &mut *q;
        q.freq.fill(0.0);
        let mut insts: c_int = 0;
        let mut rc = api.xInstCount.unwrap()(fts, &mut insts);
        let inst = api.xInst.unwrap();
        let mut i = 0;
        while rc == ffi::SQLITE_OK && i < insts {
            let (mut phrase, mut col, mut off): (c_int, c_int, c_int) = (0, 0, 0);
            rc = inst(fts, i, &mut phrase, &mut col, &mut off);
            if rc == ffi::SQLITE_OK {
                q.freq[phrase as usize] += 1.0;
            }
            i += 1;
        }
        let mut d = 0.0f64;
        if rc == ffi::SQLITE_OK {
            match q.lens.as_ref().and_then(|l| l.get(api.xRowid.unwrap()(fts))) {
                Some(n) => d = n as f64,
                None => {
                    let mut n: c_int = 0;
                    rc = api.xColumnSize.unwrap()(fts, -1, &mut n);
                    d = n as f64;
                }
            }
        }
        if rc != ffi::SQLITE_OK {
            return ffi::sqlite3_result_error_code(ctx, rc);
        }
        let mut score = 0.0f64;
        let length = 1.0 - B + B * d / q.avgdl;
        let blocks = q.idf.len() & !7;
        for (i, (idf, f)) in q.idf.iter().zip(&q.freq).enumerate() {
            let x = (f * (K1 + 1.0)) / denominator(*f, K1, length);
            score = if i < blocks { score + idf * x } else { combine(score, *idf, x) };
        }
        ffi::sqlite3_result_double(ctx, -1.0 * score);
    }
}

// SQLite is C, and on arm64 its compiler turns `a + b * c` into one fused
// multiply-add: in the denominator always, in the sum for all but the phrases
// its vectorised loop takes eight at a time. The same is done here, so the
// doubles match `bm25()` bit for bit on this build; `cpu-perf-search-poc
// rank-check` verifies it. Built otherwise, a score can differ in its last bit.
#[cfg(target_arch = "aarch64")]
#[inline(always)]
fn combine(score: f64, idf: f64, x: f64) -> f64 {
    idf.mul_add(x, score)
}
#[cfg(target_arch = "aarch64")]
#[inline(always)]
fn denominator(f: f64, k1: f64, x: f64) -> f64 {
    k1.mul_add(x, f)
}
#[cfg(not(target_arch = "aarch64"))]
#[inline(always)]
fn combine(score: f64, idf: f64, x: f64) -> f64 {
    score + idf * x
}
#[cfg(not(target_arch = "aarch64"))]
#[inline(always)]
fn denominator(f: f64, k1: f64, x: f64) -> f64 {
    f + k1 * x
}

/// Add `bm25_lens(chunks_fts, counts)` to this connection. False if FTS5 would not take it.
pub fn register(con: &Connection, shared: &Arc<Shared>) -> bool {
    unsafe {
        let db = con.handle();
        let mut stmt: *mut ffi::sqlite3_stmt = std::ptr::null_mut();
        let mut api: *mut ffi::fts5_api = std::ptr::null_mut();
        if ffi::sqlite3_prepare_v2(db, c"SELECT fts5(?1)".as_ptr(), -1, &mut stmt, std::ptr::null_mut()) != ffi::SQLITE_OK {
            return false;
        }
        ffi::sqlite3_bind_pointer(stmt, 1, &mut api as *mut _ as *mut c_void, c"fts5_api_ptr".as_ptr(), None);
        ffi::sqlite3_step(stmt);
        ffi::sqlite3_finalize(stmt);
        if api.is_null() {
            return false;
        }
        let Some(create) = (*api).xCreateFunction else { return false };
        let data = Arc::into_raw(shared.clone()) as *mut c_void;
        // FTS5 calls free_shared when the connection closes, and at once if this fails
        create(api, c"bm25_lens".as_ptr(), data, Some(bm25_lens), Some(free_shared)) == ffi::SQLITE_OK
    }
}
