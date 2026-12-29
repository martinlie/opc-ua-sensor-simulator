//! Nordvik Refinery OPC UA simulator: Rust runtime for large plants (100k-1M tags).
//!
//! The plant model comes from the Python side (tools/export_plant.py), so tags, NodeIds, metadata and
//! documentation (P&IDs, DEXPI) stay the same as for the Python server. Adds an in-memory raw history
//! so clients can read back what they missed while reconnecting.

mod alarms;
mod calc;
mod dcs;
mod history;
mod manager;
mod plant;
mod sim;

use std::path::PathBuf;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use clap::Parser;
use opcua::server::address_space::AddressSpace;
use opcua::server::node_manager::memory::InMemoryNodeManagerBuilder;
use opcua::server::node_manager::ServerContext;
use opcua::crypto::SecurityPolicy;
use opcua::server::{ServerBuilder, SubscriptionCache, ANONYMOUS_USER_TOKEN_ID};
use opcua::types::{AttributeId, DateTime, MessageSecurityMode};
use tracing::{info, warn};

use history::{Frame, History};
use manager::{NvrManager, Shared};
use plant::{Kind, Rate};

#[derive(Parser, Debug)]
#[command(about = "Nordvik Refinery OPC UA simulator (Rust runtime)")]
struct Args {
    /// Plant model from tools/export_plant.py
    #[arg(long)]
    plant: PathBuf,
    #[arg(long, default_value = "127.0.0.1")]
    host: String,
    #[arg(long, default_value_t = 4840)]
    port: u16,
    /// Seconds between publishing fast tags (the simulation tick)
    #[arg(long, default_value_t = 1000)]
    fast_ms: u64,
    /// Seconds between publishing slow tags
    #[arg(long, default_value_t = 10.0)]
    slow_s: f64,
    /// Seconds between lab samples per lab tag
    #[arg(long, default_value_t = 3600.0)]
    lab_s: f64,
    /// Average share of PVs and lab values with a sensor fault
    #[arg(long, default_value_t = 0.01)]
    faults: f64,
    /// Mean fault duration in seconds
    #[arg(long, default_value_t = 600.0)]
    fault_duration: f64,
    #[arg(long)]
    no_alarms: bool,
    /// Process upsets per hour per 1000 alarm tags
    #[arg(long, default_value_t = 20.0)]
    upsets_per_hour: f64,
    /// Warnings and messages per hour per 1000 alarm tags
    #[arg(long, default_value_t = 15.0)]
    messages_per_hour: f64,
    #[arg(long, default_value_t = 42)]
    seed: u64,
    /// Leave out EURange, EngineeringUnits, state texts and HA configuration (faster start, less memory)
    #[arg(long)]
    no_metadata: bool,
    /// Seconds of raw history kept in memory for HistoryRead (0 disables)
    #[arg(long, default_value_t = 600.0)]
    history_s: f64,
    /// Memory cap for the history in MB; the oldest data goes first
    #[arg(long, default_value_t = 4096.0)]
    history_mb: f64,
    /// Most values one HistoryRead call returns over all its nodes (about 30 bytes each); the rest comes
    /// with continuation points, so replies fit the client's message size even with numValuesPerNode 0
    #[arg(long, default_value_t = 1_000_000)]
    history_max_values: usize,
    /// Seconds between status lines
    #[arg(long, default_value_t = 10.0)]
    stats_s: f64,
    /// Exception reporting: publish an analog value only when it moved at least this many percent of its
    /// range since the last published value (0 publishes every change, like the Python server). Setpoints,
    /// status, lab values and quality changes are always published.
    #[arg(long, default_value_t = 0.0)]
    deadband: f64,
}

/// Memory the process has committed (private bytes on Windows, resident set elsewhere), in MB.
#[cfg(windows)]
fn process_mb() -> f64 {
    #[repr(C)]
    #[derive(Default)]
    struct Counters {
        cb: u32,
        page_fault_count: u32,
        peak_working_set: usize,
        working_set: usize,
        quota_peak_paged_pool: usize,
        quota_paged_pool: usize,
        quota_peak_non_paged_pool: usize,
        quota_non_paged_pool: usize,
        pagefile: usize,
        peak_pagefile: usize,
        private: usize,
    }
    unsafe extern "system" {
        fn GetCurrentProcess() -> isize;
        fn K32GetProcessMemoryInfo(process: isize, counters: *mut Counters, cb: u32) -> i32;
    }
    let mut c = Counters { cb: std::mem::size_of::<Counters>() as u32, ..Default::default() };
    // SAFETY: the pseudo handle needs no closing and the struct matches PROCESS_MEMORY_COUNTERS_EX
    let ok = unsafe { K32GetProcessMemoryInfo(GetCurrentProcess(), &mut c, c.cb) };
    if ok != 0 { c.private as f64 / 1048576.0 } else { f64::NAN }
}

#[cfg(not(windows))]
fn process_mb() -> f64 {
    std::fs::read_to_string("/proc/self/status").ok()
        .and_then(|s| s.lines().find(|l| l.starts_with("VmRSS:"))
            .and_then(|l| l.split_whitespace().nth(1)?.parse::<f64>().ok()))
        .map_or(f64::NAN, |kb| kb / 1024.0)
}

/// Nodes per HistoryRead call (clients size their batches from this OperationLimit).
const MAX_NODES_PER_HISTORY_READ: usize = 100_000;

fn epoch_s() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs_f64()
}

/// Epoch seconds to DateTime ticks.
fn ticks(t: f64) -> i64 {
    (t * 1e7) as i64 + 116_444_736_000_000_000
}

#[tokio::main]
async fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(tracing_subscriber::EnvFilter::try_from_default_env()
            .unwrap_or_else(|_| "info,opcua=warn".into()))
        .init();
    let a = Args::parse();
    let t = Instant::now();
    let plant = Arc::new(plant::load(&a.plant).unwrap_or_else(|e| panic!("{e}")));
    info!("Loaded {} tags, {} equipment, {} loops from {} in {:.1} s", plant.tags.len(), plant.equipment.len(),
          plant.loops.len(), a.plant.display(), t.elapsed().as_secs_f64());
    let dt = a.fast_ms as f64 / 1000.0;
    let sim = sim::Sim::new(&plant, &sim::Options {
        dt,
        lab_interval: a.lab_s,
        fault_share: a.faults,
        fault_duration: a.fault_duration,
        seed: a.seed,
        now: epoch_s(),
    }).unwrap_or_else(|e| panic!("{e}"));

    let shared = Arc::new(Shared::new(plant.clone(), !a.no_metadata, History::new(a.history_s, a.history_mb), a.history_max_values));
    let n = plant.tags.len();
    let sh = shared.clone();
    let manager = InMemoryNodeManagerBuilder::new(move |ctx: ServerContext, space: &mut AddressSpace| {
        NvrManager::build(sh, &ctx, space)
    });
    let mut builder = ServerBuilder::new_anonymous("Nordvik Refinery OPC UA simulator")
        .application_uri("urn:opc-ua-sensor-simulator:server")
        .product_uri("urn:opc-ua-sensor-simulator")
        // encrypted, for clients that write only over a protected connection; any client certificate is
        // accepted, as anyone may use the endpoint without security
        .add_endpoint("basic256sha256_sign_encrypt", (
            "/", SecurityPolicy::Basic256Sha256, MessageSecurityMode::SignAndEncrypt,
            &[ANONYMOUS_USER_TOKEN_ID] as &[&str],
        ))
        .trust_client_certs(true)
        .create_sample_keypair(true)
        .pki_dir("./pki")
        .host(&a.host)
        .port(a.port)
        .with_node_manager(manager)
        .max_array_length(4_000_000)
        .max_message_size(512 * 1024 * 1024)
        .max_chunk_count(8192)
        // HistoryRead stops at --history-max-values and gives every node it did not finish a
        // continuation point, so one call with max_nodes_per_history_read_data nodes can need that
        // many; with fewer, the rest got BadNoContinuationPoints and clients skipped those tags
        .max_history_continuation_points(2 * MAX_NODES_PER_HISTORY_READ)
        .max_session_timeout_ms(3_600_000)
        .diagnostics_enabled(false);
    {
        let l = builder.limits_mut();
            l.subscriptions.max_monitored_items_per_sub = 2_000_000;
            l.subscriptions.max_queued_notifications = 4_000_000;
            l.subscriptions.max_notifications_per_publish = 200_000;
            l.operational.max_monitored_items_per_call = 2_000_000;
            l.operational.max_nodes_per_read = 2_000_000;
            l.operational.max_nodes_per_history_read_data = MAX_NODES_PER_HISTORY_READ;
            l.operational.max_nodes_per_browse = 100_000;
        l.operational.max_nodes_per_write = 100_000;
    }
    let (server, handle) = builder.build().unwrap_or_else(|e| panic!("server: {e}"));
    let subs = handle.subscriptions().clone();
    info!("Serving {n} tags on opc.tcp://{}:{}/ (namespace {}), history {} s", a.host, a.port, plant.namespace,
          a.history_s);

    // commands typed in the server's window; without one, reading ends at once
    let (sh, su) = (shared.clone(), subs.clone());
    std::thread::Builder::new().name("commands".into())
        .spawn(move || {
            for line in std::io::stdin().lines().map_while(Result::ok) {
                let line = line.trim();
                if !line.is_empty() {
                    let (changed, said) = sh.dcs.command(line);
                    sh.notify_dcs(&su, changed);
                    info!("DCS: {said}");
                }
            }
        }).unwrap();

    // the link to a supervisory controller goes by the second, whatever the simulation's tick and load
    let (sh, su) = (shared.clone(), subs.clone());
    std::thread::Builder::new().name("dcs".into())
        .spawn(move || {
            let mut next = Instant::now();
            loop {
                sh.notify_dcs(&su, sh.dcs.step(Instant::now()));
                // seconds that were missed, as when the computer slept, are not caught up on
                next = (next + Duration::from_secs(1)).max(Instant::now());
                std::thread::sleep(next.saturating_duration_since(Instant::now()));
            }
        }).unwrap();

    let args = Arc::new(a);
    let sh = shared.clone();
    let ar = args.clone();
    std::thread::Builder::new().name("publisher".into())
        .spawn(move || publisher(sh, sim, subs, ar)).unwrap();
    server.run().await.unwrap_or_else(|e| panic!("server: {e}"));
}

/// Steps the simulation once per tick and publishes changed values: fast tags every tick, slow tags every
/// slow_s, setpoints and status when they change, lab values when a new sample arrives.
fn publisher(sh: Arc<Shared>, mut sim: sim::Sim, subs: Arc<SubscriptionCache>, a: Arc<Args>) {
    let plant = sh.plant.clone();
    let n = plant.tags.len();
    let ns = sh.ns();
    let mut alarms = (!a.no_alarms)
        .then(|| alarms::AlarmEngine::new(&plant, &sim, ns, a.seed, a.upsets_per_hour, a.messages_per_hour));
    let slow_every = ((a.slow_s * 1000.0 / a.fast_ms as f64).round() as u64).max(1);
    let fast: Vec<u32> = (0..n as u32).filter(|&i| {
        let t = &plant.tags[i as usize];
        t.rate == Rate::Fast && !matches!(t.kind, Kind::Sp | Kind::Status)
    }).collect();
    let slow: Vec<u32> = (0..n as u32).filter(|&i| {
        let t = &plant.tags[i as usize];
        t.rate == Rate::Slow && !matches!(t.kind, Kind::Sp | Kind::Status)
    }).collect();
    let on_change: Vec<u32> = (0..n as u32)
        .filter(|&i| matches!(plant.tags[i as usize].kind, Kind::Sp | Kind::Status)).collect();
    let mut last_v: Vec<f64> = vec![f64::NAN; n];
    let mut last_q: Vec<u8> = vec![255; n];
    // per tag deadband in engineering units (0 for booleans and setpoints)
    let band: Vec<f64> = (0..n).map(|k| {
        let t = &plant.tags[k];
        if t.boolean || t.kind == Kind::Sp { 0.0 } else { a.deadband / 100.0 * sim.span[k] }
    }).collect();

    let period = Duration::from_millis(a.fast_ms);
    let mut next = Instant::now();
    let mut tick: u64 = 0;
    let (mut writes, mut step_s, mut pub_s, mut late, mut stat_ticks) = (0u64, 0f64, 0f64, 0u64, 0u64);
    let mut last_stats = Instant::now();
    let mut changed: Vec<u32> = Vec::with_capacity(n);
    loop {
        let now_i = Instant::now();
        if now_i < next {
            std::thread::sleep(next - now_i);
        } else if now_i - next > period {
            late += 1;
            next = now_i;
        }
        next += period;
        let t0 = Instant::now();
        let now = epoch_s();

        // client setpoint writes since the last tick
        for (pos, v) in std::mem::take(&mut *sh.sp_writes.lock().unwrap()) {
            sim.set_external_sp(pos, v);
        }
        let mut lab = sim.step(now);
        if tick == 0 {
            // the initial lab results (taken at start-up, with their sample times) go out with the first tick
            lab = sim.lb_idx.clone();
        }
        if let Some(al) = alarms.as_mut() {
            al.apply_upsets(now, &mut sim);
        }
        let t1 = Instant::now();

        // collect what to publish this tick
        changed.clear();
        let consider = |i: u32, changed: &mut Vec<u32>, last_v: &mut [f64], last_q: &mut [u8]| {
            let k = i as usize;
            let (v, q) = (sim.out[k], sim.quality[k]);
            let moved = if band[k] > 0.0 { (v - last_v[k]).abs() >= band[k] || last_v[k].is_nan() } else { v != last_v[k] };
            if moved || q != last_q[k] {
                last_v[k] = v;
                last_q[k] = q;
                changed.push(i);
            }
        };
        for &i in &fast {
            consider(i, &mut changed, &mut last_v, &mut last_q);
        }
        if tick % slow_every == 0 {
            for &i in &slow {
                consider(i, &mut changed, &mut last_v, &mut last_q);
            }
        }
        for &i in &on_change {
            consider(i, &mut changed, &mut last_v, &mut last_q);
        }
        let now_ticks = ticks(now);
        let mut src = Vec::new();
        for &i in &lab {
            let k = i;
            last_v[k] = sim.out[k];
            last_q[k] = sim.quality[k];
            changed.push(k as u32);
        }
        changed.sort_unstable();
        changed.dedup();
        for &i in &lab {
            let pos = changed.binary_search(&(i as u32)).unwrap();
            src.push((pos as u32, ticks(sim.lab_source_time(i))));
        }
        src.sort_unstable();

        // publish: shared values (Read), subscriptions, history
        for (pos, &i) in changed.iter().enumerate() {
            let k = i as usize;
            sh.values[k].store(sim.out[k].to_bits(), Ordering::Relaxed);
            sh.quality[k].store(sim.quality[k], Ordering::Relaxed);
            let s = match src.binary_search_by(|x| x.0.cmp(&(pos as u32))) {
                Ok(j) => src[j].1,
                Err(_) => now_ticks,
            };
            sh.source[k].store(s, Ordering::Relaxed);
        }
        let ids = sh.node_ids.get().unwrap();
        let server_time = DateTime::from(now_ticks);
        let idx = std::cell::Cell::new(0usize);
        subs.maybe_notify(
            changed.iter().map(|&i| {
                idx.set(i as usize);
                (&ids[i as usize], AttributeId::Value)
            }),
            |_, _, _, _| {
                let k = idx.get();
                Some(sh.data_value(k, sim.out[k], sim.quality[k], sh.source[k].load(Ordering::Relaxed), server_time))
            },
        );
        sh.history.push(Frame {
            time: now_ticks,
            tags: changed.iter().map(|&i| i | (sim.quality[i as usize] as u32) << 30).collect(),
            vals: changed.iter().map(|&i| sim.out[i as usize]).collect(),
            src,
        });
        if let Some(al) = alarms.as_mut() {
            al.step(now, &plant, &sim, &subs);
        }
        writes += changed.len() as u64;
        step_s += (t1 - t0).as_secs_f64();
        pub_s += t1.elapsed().as_secs_f64();
        stat_ticks += 1;
        tick += 1;

        if last_stats.elapsed().as_secs_f64() >= a.stats_s {
            let el = last_stats.elapsed().as_secs_f64();
            let f = sim.fault_counts();
            let (hs, hn, hb) = sh.history.stats();
            let (ev, act) = alarms.as_ref().map(|al| (al.events, al.active_count)).unwrap_or((0, 0));
            info!("{:.0} writes/s | sim {:.1} ms, publish {:.1} ms per tick | faults bad {} stuck {} uncertain {} spike {} \
                   | alarms active {act}, events {ev} | history {hs:.0} s, {:.1}M samples, {:.0} MB | process {:.0} MB{}",
                  writes as f64 / el, step_s * 1e3 / stat_ticks as f64, pub_s * 1e3 / stat_ticks as f64,
                  f[0], f[1], f[2], f[3], hn as f64 / 1e6, hb as f64 / 1048576.0, process_mb(),
                  if late > 0 { format!(" | {late} late ticks") } else { String::new() });
            if late > 0 {
                warn!("publisher cannot keep up with --fast-ms {}", a.fast_ms);
            }
            (writes, step_s, pub_s, late, stat_ticks) = (0, 0.0, 0.0, 0, 0);
            last_stats = Instant::now();
        }
    }
}
