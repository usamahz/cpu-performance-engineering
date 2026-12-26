//! Closed-loop MCP load generator for the shared-search experiment.
//!
//! Each simulated client holds its own HTTP connection, performs the MCP
//! handshake once, then calls `lookup(scope="sources")` back to back for the
//! measured window. The same binary drives the Python and the Rust server.
//!
//!   loadgen --url http://127.0.0.1:8765/mcp --clients 5 --duration 10 --warmup 2 \
//!           --workload varied|repeated --queries queries.json [--out result.json]
//!   loadgen --url ... --queries queries.json --dump answers.json   (each base query once)
//!
//! Closed loop: a slow response delays that client's next request, so the
//! percentiles describe service time under N busy clients, not what an
//! open-loop arrival process would see (coordinated omission applies).

use anyhow::{anyhow, bail, Context, Result};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

const PROTOCOL: &str = "2025-06-18";

struct Rng(u64);

impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    fn below(&mut self, n: usize) -> usize {
        (self.next() % n as u64) as usize
    }
}

/// A few words of one question followed by a few of another: nearly always a
/// query the server has not seen, made of the fixture's own vocabulary.
fn varied(rng: &mut Rng, base: &[Vec<String>]) -> String {
    let mut words: Vec<&str> = Vec::new();
    for _ in 0..2 {
        let q = &base[rng.below(base.len())];
        let take = (2 + rng.below(3)).min(q.len());
        let start = rng.below(q.len() - take + 1);
        words.extend(q[start..start + take].iter().map(String::as_str));
    }
    words.join(" ")
}

struct Client {
    http: reqwest::Client,
    url: String,
    version: String,
    next_id: u64,
}

impl Client {
    async fn post(&self, body: &Value) -> Result<(u16, String)> {
        let resp = self
            .http
            .post(&self.url)
            .header("accept", "application/json, text/event-stream")
            .header("mcp-protocol-version", &self.version)
            .json(body)
            .send()
            .await?;
        let status = resp.status().as_u16();
        let sse = resp.headers().get("content-type").and_then(|v| v.to_str().ok()).is_some_and(|v| v.starts_with("text/event-stream"));
        let text = resp.text().await?;
        if sse {
            let data = text.lines().rev().find_map(|l| l.strip_prefix("data:")).unwrap_or("").trim().to_string();
            return Ok((status, data));
        }
        Ok((status, text))
    }

    async fn connect(url: &str) -> Result<Self> {
        let http = reqwest::Client::builder().pool_max_idle_per_host(1).tcp_nodelay(true).build()?;
        let mut c = Client { http, url: url.to_string(), version: PROTOCOL.to_string(), next_id: 1 };
        let init = json!({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "loadgen", "version": "0.1"}}});
        let (status, body) = c.post(&init).await?;
        if status != 200 {
            bail!("initialize: HTTP {status}: {body}");
        }
        let v: Value = serde_json::from_str(&body).context("initialize response")?;
        if let Some(ver) = v["result"]["protocolVersion"].as_str() {
            c.version = ver.to_string();
        }
        let (status, body) = c.post(&json!({"jsonrpc": "2.0", "method": "notifications/initialized"})).await?;
        if !(200..300).contains(&status) {
            bail!("initialized: HTTP {status}: {body}");
        }
        Ok(c)
    }

    /// The tool's text, or what went wrong.
    async fn lookup(&mut self, query: &str, limit: u64) -> Result<String> {
        self.next_id += 1;
        let call = json!({"jsonrpc": "2.0", "id": self.next_id, "method": "tools/call", "params": {
            "name": "lookup", "arguments": {"query": query, "scope": "sources", "limit": limit}}});
        let (status, body) = self.post(&call).await?;
        if status != 200 {
            bail!("HTTP {status}: {}", &body[..body.len().min(200)]);
        }
        let v: Value = serde_json::from_str(&body).context("tool response")?;
        if !v["error"].is_null() {
            bail!("JSON-RPC error: {}", v["error"]);
        }
        if v["result"]["isError"].as_bool().unwrap_or(false) {
            bail!("tool error: {}", v["result"]["content"][0]["text"]);
        }
        let text = v["result"]["content"][0]["text"].as_str().ok_or_else(|| anyhow!("no text content"))?;
        if !text.starts_with("# Passages for") {
            bail!("unexpected answer: {}", &text[..text.len().min(120)]);
        }
        Ok(text.to_string())
    }
}

fn percentile(sorted: &[u64], p: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let rank = ((p / 100.0) * sorted.len() as f64).ceil() as usize;
    sorted[rank.clamp(1, sorted.len()) - 1] as f64 / 1e6
}

#[tokio::main]
async fn main() -> Result<()> {
    let raw: Vec<String> = std::env::args().skip(1).collect();
    let mut args: HashMap<String, String> = HashMap::new();
    for pair in raw.chunks(2) {
        let [k, v] = pair else { bail!("arguments come in --key value pairs") };
        args.insert(k.trim_start_matches("--").to_string(), v.clone());
    }
    let get = |k: &str, d: &str| args.get(k).cloned().unwrap_or_else(|| d.to_string());
    let url = args.get("url").cloned().ok_or_else(|| anyhow!("--url is required"))?;
    let queries: Vec<String> = serde_json::from_str(&std::fs::read_to_string(args.get("queries").ok_or_else(|| anyhow!("--queries is required"))?)?)?;
    let limit: u64 = get("limit", "10").parse()?;

    if let Some(path) = args.get("dump") {
        let mut c = Client::connect(&url).await?;
        let mut out = Vec::new();
        for q in &queries {
            out.push(json!({"query": q, "text": c.lookup(q, limit).await?}));
        }
        std::fs::write(path, serde_json::to_vec(&out)?)?;
        return Ok(());
    }

    let clients: usize = get("clients", "1").parse()?;
    let duration = Duration::from_secs_f64(get("duration", "10").parse()?);
    let warmup = Duration::from_secs_f64(get("warmup", "2").parse()?);
    let workload = get("workload", "varied");
    let seed: u64 = get("seed", "20261209").parse()?;
    let repeat: usize = get("repeat-set", "8").parse()?;
    let base: Arc<Vec<Vec<String>>> =
        Arc::new(queries.iter().map(|q| q.split_whitespace().map(str::to_string).collect::<Vec<_>>()).filter(|w: &Vec<String>| w.len() >= 2).collect());
    let queries = Arc::new(queries);

    let recording = Arc::new(AtomicBool::new(false));
    let stop = Arc::new(AtomicBool::new(false));
    let bytes = Arc::new(AtomicU64::new(0));
    let mut tasks = Vec::new();
    for i in 0..clients {
        let (url, workload, base, queries) = (url.clone(), workload.clone(), base.clone(), queries.clone());
        let (recording, stop, bytes) = (recording.clone(), stop.clone(), bytes.clone());
        tasks.push(tokio::spawn(async move {
            let mut lat: Vec<u64> = Vec::new();
            let mut errors: Vec<String> = Vec::new();
            let mut c = match Client::connect(&url).await {
                Ok(c) => c,
                Err(e) => return (lat, vec![format!("connect: {e:#}")]),
            };
            let mut rng = Rng(seed.wrapping_mul(0x9E37_79B9_7F4A_7C15).wrapping_add(i as u64 + 1) | 1);
            let mut n = i;
            while !stop.load(Ordering::Relaxed) {
                let q = if workload == "repeated" {
                    n += 1;
                    queries[n % repeat.min(queries.len())].clone()
                } else {
                    varied(&mut rng, &base)
                };
                let t0 = Instant::now();
                let res = c.lookup(&q, limit).await;
                let took = t0.elapsed().as_nanos() as u64;
                if !recording.load(Ordering::Relaxed) {
                    continue;
                }
                match res {
                    Ok(text) => {
                        lat.push(took);
                        bytes.fetch_add(text.len() as u64, Ordering::Relaxed);
                    }
                    Err(e) => errors.push(format!("{e:#}")),
                }
            }
            (lat, errors)
        }));
    }
    tokio::time::sleep(warmup).await;
    recording.store(true, Ordering::Relaxed);
    let t0 = Instant::now();
    tokio::time::sleep(duration).await;
    let elapsed = t0.elapsed().as_secs_f64();
    stop.store(true, Ordering::Relaxed);
    recording.store(false, Ordering::Relaxed);

    let mut lat: Vec<u64> = Vec::new();
    let mut errors: Vec<String> = Vec::new();
    for t in tasks {
        let (l, e) = t.await?;
        lat.extend(l);
        errors.extend(e);
    }
    lat.sort_unstable();
    let ok = lat.len();
    let mean = if ok > 0 { lat.iter().sum::<u64>() as f64 / ok as f64 / 1e6 } else { 0.0 };
    let result = json!({
        "workload": workload, "clients": clients, "seconds": (elapsed * 1000.0).round() / 1000.0,
        "requests": ok, "errors": errors.len(), "first_error": errors.first(),
        "throughput_rps": (ok as f64 / elapsed * 10.0).round() / 10.0,
        "latency_ms": {
            "mean": mean, "p50": percentile(&lat, 50.0), "p90": percentile(&lat, 90.0), "p95": percentile(&lat, 95.0),
            "p99": percentile(&lat, 99.0), "max": percentile(&lat, 100.0),
        },
        "mean_answer_bytes": if ok > 0 { bytes.load(Ordering::Relaxed) / ok as u64 } else { 0 },
    });
    let text = serde_json::to_string(&result)?;
    match args.get("out") {
        Some(path) => std::fs::write(path, &text)?,
        None => println!("{text}"),
    }
    Ok(())
}
