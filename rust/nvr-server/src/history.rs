//! In-memory raw history of everything published, for HistoryRead (ReadRawModifiedDetails).
//!
//! One frame per tick: the tags written in that tick (sorted, quality in the top 2 bits) and their
//! values, 12 bytes per sample. Lab values carry their own sample time. Frames older than the
//! configured window, or beyond the memory cap, are dropped.

use std::collections::VecDeque;
use std::sync::{Arc, RwLock};

pub const TAG_MASK: u32 = (1 << 30) - 1;

pub struct Frame {
    /// DateTime ticks (100 ns since 1601) of the write
    pub time: i64,
    /// tag | quality << 30, sorted by tag
    pub tags: Vec<u32>,
    pub vals: Vec<f64>,
    /// (position in tags, source time) for samples whose source time differs from `time` (lab values)
    pub src: Vec<(u32, i64)>,
}

impl Frame {
    pub fn bytes(&self) -> usize {
        self.tags.len() * 12 + self.src.len() * 16 + 64
    }

    pub fn find(&self, tag: u32) -> Option<usize> {
        self.tags.binary_search_by(|t| (t & TAG_MASK).cmp(&tag)).ok()
    }

    pub fn source_time(&self, pos: usize) -> i64 {
        match self.src.binary_search_by(|s| s.0.cmp(&(pos as u32))) {
            Ok(k) => self.src[k].1,
            Err(_) => self.time,
        }
    }
}

pub struct History {
    pub window_ticks: i64,
    pub max_bytes: usize,
    frames: RwLock<VecDeque<Arc<Frame>>>,
    bytes: std::sync::atomic::AtomicUsize,
}

impl History {
    pub fn new(window_s: f64, max_mb: f64) -> Self {
        History {
            window_ticks: (window_s * 1e7) as i64,
            max_bytes: (max_mb * 1048576.0) as usize,
            frames: RwLock::new(VecDeque::new()),
            bytes: Default::default(),
        }
    }

    pub fn enabled(&self) -> bool {
        self.window_ticks > 0 && self.max_bytes > 0
    }

    pub fn push(&self, f: Frame) {
        if !self.enabled() {
            return;
        }
        use std::sync::atomic::Ordering::Relaxed;
        let mut fr = self.frames.write().unwrap();
        let cutoff = f.time - self.window_ticks;
        self.bytes.fetch_add(f.bytes(), Relaxed);
        fr.push_back(Arc::new(f));
        while let Some(front) = fr.front() {
            if front.time < cutoff || self.bytes.load(Relaxed) > self.max_bytes {
                self.bytes.fetch_sub(front.bytes(), Relaxed);
                fr.pop_front();
            } else {
                break;
            }
        }
    }

    /// Snapshot of the frames (cheap: Arc clones), so readers never hold the lock for long.
    pub fn snapshot(&self) -> Vec<Arc<Frame>> {
        self.frames.read().unwrap().iter().cloned().collect()
    }

    /// (seconds covered, samples, bytes)
    pub fn stats(&self) -> (f64, usize, usize) {
        let fr = self.frames.read().unwrap();
        let span = match (fr.front(), fr.back()) {
            (Some(a), Some(b)) => (b.time - a.time) as f64 / 1e7,
            _ => 0.0,
        };
        (span, fr.iter().map(|f| f.tags.len()).sum(), self.bytes.load(std::sync::atomic::Ordering::Relaxed))
    }
}
