//! Port of `cpu_perf/text.py`: tokenising, British/American folding, the
//! light stemmer and the synonym table. The word lists come from
//! `constants.json`, written from the Python module by `scripts/build_fixture.py
//! --constants`, so the two cannot drift apart silently.

use regex::Regex;
use serde::Deserialize;
use std::collections::{HashMap, HashSet};
use unicode_normalization::UnicodeNormalization;

pub const STEM_PREFIX: &str = "zz";
const MAX_IDENT: usize = 64;

#[derive(Deserialize)]
struct Constants {
    stopwords: Vec<String>,
    ise_except: Vec<String>,
    word_map: HashMap<String, String>,
    stem_suffixes: Vec<String>,
    synonym_groups: Vec<Vec<String>>,
}

pub type Phrase = Vec<String>;

pub struct Text {
    stop: HashSet<String>,
    ise_except: HashSet<String>,
    word_map: HashMap<String, String>,
    stem_suffixes: Vec<String>,
    token: Regex,
    ll_words: Regex,
    size: Regex,
    ise: Regex,
    yse: Regex,
    tre: Regex,
    separators: Regex,
    dot_slash: Regex,
    under_dash: Regex,
    ident: Regex,
    /// phrase -> the other members of its synonym groups, in table order
    pub synonyms: HashMap<Phrase, Vec<Phrase>>,
}

fn is_alpha(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b.is_ascii_lowercase())
}

fn is_digit(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())
}

/// `unicodedata.normalize("NFKC", text).casefold().replace("c++", "cpp ")`.
/// Only ASCII letters and digits ever form tokens, so of casefold's special
/// cases only the ones that produce ASCII matter; sharp s is the one handled.
pub fn normalise(text: &str) -> String {
    let nfkc: String = text.nfkc().collect();
    let mut folded = nfkc.to_lowercase();
    if folded.contains('ß') {
        folded = folded.replace('ß', "ss");
    }
    folded.replace("c++", "cpp ")
}

impl Text {
    pub fn new() -> Self {
        let c: Constants = serde_json::from_str(include_str!("constants.json")).expect("constants.json");
        let mut t = Text {
            stop: c.stopwords.into_iter().collect(),
            ise_except: c.ise_except.into_iter().collect(),
            word_map: c.word_map,
            stem_suffixes: c.stem_suffixes,
            token: Regex::new(r"[a-z0-9]+(?:[+#]+|(?:[._\-/][a-z0-9]+)*)").unwrap(),
            ll_words: Regex::new(
                r"^(model|cancel|label|travel|signal|level|tunnel|channel|fuel|total|marshal|panel|pixel|funnel)l(ed|ing|er|ers)$",
            )
            .unwrap(),
            size: Regex::new(r"size[ds]?$").unwrap(),
            ise: Regex::new(r"^(.{4,})is(ation|ations|e|ed|es|er|ers|ing)$").unwrap(),
            yse: Regex::new(r"^(.{3,})ys(e|ed|es|ing)$").unwrap(),
            tre: Regex::new(r"^(.*[^aeiou])tre$").unwrap(),
            separators: Regex::new(r"[._\-/]+").unwrap(),
            dot_slash: Regex::new(r"[./]+").unwrap(),
            under_dash: Regex::new(r"[_\-]+").unwrap(),
            ident: Regex::new(r"[a-z0-9]+(?:[._\-/][a-z0-9]+)+").unwrap(),
            synonyms: HashMap::new(),
        };
        let mut table: HashMap<Phrase, Vec<Phrase>> = HashMap::new();
        for group in &c.synonym_groups {
            let toks: Vec<Phrase> = group.iter().map(|m| t.tokens(m)).filter(|p| !p.is_empty()).collect();
            for (i, phrase) in toks.iter().enumerate() {
                let slot = table.entry(phrase.clone()).or_default();
                for (j, other) in toks.iter().enumerate() {
                    if j != i && !slot.contains(other) {
                        slot.push(other.clone());
                    }
                }
            }
        }
        t.synonyms = table;
        t
    }

    /// British to American spelling and plural to singular, for one lower-case word.
    pub fn fold(&self, word: &str) -> String {
        if let Some(w) = self.word_map.get(word) {
            return w.clone();
        }
        if !is_alpha(word) || word.len() <= 3 {
            return word.to_string();
        }
        let mut w = word.to_string();
        if w.ends_with("ies") && w.len() > 4 {
            w.truncate(w.len() - 3);
            w.push('y');
        } else if w.ends_with("sses") {
            w.truncate(w.len() - 2);
        } else if w.ends_with('s')
            && !["ss", "us", "is", "os", "as"].iter().any(|e| w.ends_with(e))
            && w.len() > 3
        {
            w.truncate(w.len() - 1);
        }
        if let Some(m) = self.word_map.get(&w) {
            return m.clone();
        }
        if let Some(c) = self.ll_words.captures(&w) {
            return format!("{}{}", &c[1], &c[2]);
        }
        if !self.ise_except.contains(&w) && !self.size.is_match(&w) {
            if let Some(c) = self.ise.captures(&w) {
                w = format!("{}iz{}", &c[1], &c[2]);
            }
        }
        if let Some(c) = self.yse.captures(&w) {
            w = format!("{}yz{}", &c[1], &c[2]);
        }
        if w.len() >= 6 && w.ends_with("our") {
            w.truncate(w.len() - 3);
            w.push_str("or");
        }
        if w.len() >= 5 {
            if let Some(c) = self.tre.captures(&w) {
                w = format!("{}ter", &c[1]);
            }
        }
        w
    }

    /// An aggressive stem used in a low-weight second space.
    pub fn stem(&self, word: &str) -> String {
        if !is_alpha(word) || word.len() <= 4 {
            return word.to_string();
        }
        let mut w = word.to_string();
        for _ in 0..2 {
            let hit = self.stem_suffixes.iter().find(|s| w.ends_with(s.as_str()) && w.len() - s.len() >= 4);
            match hit {
                Some(s) => w.truncate(w.len() - s.len()),
                None => break,
            }
        }
        if w.ends_with('e') && w.len() > 4 {
            w.truncate(w.len() - 1);
        }
        w
    }

    fn identifier_joins(&self, tok: &str, parts: &[&str]) -> Vec<String> {
        let mut out = Vec::new();
        let joined: String = parts.concat();
        if parts.len() <= 3 || (!tok.contains('/') && joined.len() <= MAX_IDENT) {
            out.push(joined.clone());
        }
        if parts.len() > 2 && (tok.contains('.') || tok.contains('/')) {
            for seg in self.dot_slash.split(tok.trim_matches(|c| c == '+' || c == '#')) {
                let sub: Vec<&str> = self.under_dash.split(seg).filter(|x| !x.is_empty()).collect();
                let j: String = sub.concat();
                if sub.len() > 1 && j.len() <= MAX_IDENT && j != joined {
                    out.push(j);
                }
            }
        }
        out
    }

    /// Folded tokens in order, with compound and alpha+number joins added.
    pub fn tokens(&self, text: &str) -> Vec<String> {
        let normal = normalise(text);
        let mut out: Vec<String> = Vec::new();
        let mut prev_alpha: Option<&str> = None;
        for m in self.token.find_iter(&normal) {
            let tok = m.as_str();
            let plain = tok.bytes().all(|b| b.is_ascii_alphanumeric());
            let parts: Vec<&str>;
            let mut compound = false;
            if plain {
                parts = vec![tok];
            } else {
                let core = tok.trim_matches(|c| c == '+' || c == '#');
                if tok.bytes().any(|b| matches!(b, b'.' | b'_' | b'-' | b'/')) {
                    parts = self.separators.split(core).filter(|p| !p.is_empty()).collect();
                } else {
                    parts = vec![if core.is_empty() { tok } else { core }];
                }
                compound = parts.len() > 1;
                if compound {
                    for j in self.identifier_joins(tok, &parts) {
                        out.push(self.fold(&j));
                    }
                }
            }
            for p in parts {
                if p.len() == 1 && !is_digit(p) && p != "c" {
                    prev_alpha = None;
                    continue;
                }
                if self.stop.contains(p) {
                    prev_alpha = None;
                    continue;
                }
                if !compound && is_digit(p) && p.len() <= 3 {
                    if let Some(prev) = prev_alpha {
                        out.push(format!("{prev}{p}"));
                    }
                }
                out.push(self.fold(p));
                prev_alpha = if !compound && is_alpha(p) { Some(p) } else { None };
            }
        }
        out
    }

    /// `store.normalise`: what the FTS index holds for a passage.
    pub fn index_form(&self, text: &str) -> String {
        let toks = self.tokens(text);
        let mut stems: Vec<String> =
            toks.iter().filter(|t| is_alpha(t)).map(|t| format!("{STEM_PREFIX}{}", self.stem(t))).collect();
        stems.sort();
        stems.dedup();
        format!("{} {}", toks.join(" "), stems.join(" "))
    }

    /// Compound names as typed, lower case: cycle_activity.stalls_l3_miss.
    pub fn identifiers(&self, query: &str) -> Vec<String> {
        let normal = normalise(query);
        let mut out: Vec<String> = Vec::new();
        for m in self.ident.find_iter(&normal) {
            let s = m.as_str();
            if (s.contains('.') || s.contains('_')) && !out.iter().any(|o| o == s) {
                out.push(s.to_string());
            }
        }
        out
    }

    pub fn is_alpha(s: &str) -> bool {
        is_alpha(s)
    }
}
