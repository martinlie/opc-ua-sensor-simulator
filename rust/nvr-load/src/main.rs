//! Load and history test client for nvr-server.
//!
//!   subscribe  subscribe to N tags and report notifications/s, latency and status codes
//!   backfill   cycle the connection: subscribe, disconnect for a gap, reconnect, read what was missed
//!              with HistoryRead, and check that it closes the gap (no tick without a value for tags
//!              that change every tick, all timestamps between the last live value and the first new one)
//!
//! NodeIds come from the same plant JSON the server loads.

#[path = "../../nvr-server/src/plant.rs"]
#[allow(dead_code)]
mod plant;

use std::path::PathBuf;
use std::sync::atomic::{AtomicI64, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use clap::{Parser, Subcommand};
use opcua::client::{ClientBuilder, DataChangeCallback, HistoryReadAction, IdentityToken, Session};
use opcua::types::{
    ByteString, DateTime, HistoryData, HistoryReadValueId, MessageSecurityMode, MonitoredItemCreateRequest,
    MonitoringMode, MonitoringParameters, NodeId, ReadRawModifiedDetails, ReadValueId, StatusCode, TimestampsToReturn,
    UserTokenPolicy, Variant,
};
use tracing::{info, warn};

#[derive(Parser)]
struct Args {
    #[arg(long)]
    plant: PathBuf,
    #[arg(long, default_value = "opc.tcp://127.0.0.1:4840/")]
    url: String,
    /// Number of tags to use (the first N in the plant; 0 = all)
    #[arg(long, default_value_t = 0)]
    tags: usize,
    /// Subscriptions to spread the monitored items over
    #[arg(long, default_value_t = 10)]
    subs: usize,
    /// Publishing interval, ms
    #[arg(long, default_value_t = 1000)]
    publish_ms: u64,
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    Subscribe {
        #[arg(long, default_value_t = 60)]
        secs: u64,
    },
    Backfill {
        #[arg(long, default_value_t = 3)]
        rounds: u32,
        /// Seconds connected before each disconnect
        #[arg(long, default_value_t = 20)]
        connected: u64,
        /// Seconds disconnected
        #[arg(long, default_value_t = 30)]
        gap: u64,
        /// Nodes per HistoryRead call
        #[arg(long, default_value_t = 1000)]
        batch: usize,
        /// Values per node per HistoryRead call (forces continuation points)
        #[arg(long, default_value_t = 0)]
        per_node: u32,
    },
}

struct Live {
    notifications: AtomicU64,
    not_good: AtomicU64,
    latency_us_sum: AtomicU64,
    latency_us_max: AtomicU64,
    /// tag of the largest latency since the last report
    max_tag: AtomicU64,
    /// per subscription: (latency sum us, count) since the last report
    per_sub: Vec<(AtomicU64, AtomicU64)>,
}

async fn connect(url: &str) -> Arc<Session> {
    let mut client = ClientBuilder::new()
        .application_name("nvr-load")
        .application_uri("urn:opc-ua-sensor-simulator:load")
        .product_uri("urn:opc-ua-sensor-simulator")
        .create_sample_keypair(true)
        .pki_dir("./pki-client")
        .trust_server_certs(true)
        .session_retry_limit(3)
        .max_array_length(4_000_000)
        .max_message_size(512 * 1024 * 1024)
        .max_chunk_count(16_384)
        .request_timeout(Duration::from_secs(120))
        .recreate_subscriptions(false)
        .client()
        .expect("client config");
    let endpoint = (url, "http://opcfoundation.org/UA/SecurityPolicy#None", MessageSecurityMode::None,
                    UserTokenPolicy::anonymous());
    let (session, event_loop) = client.connect_to_matching_endpoint(endpoint, IdentityToken::Anonymous).await
        .expect("connect");
    event_loop.spawn();
    session.wait_for_connection().await;
    session
}

async fn namespace(session: &Session, uri: &str) -> u16 {
    session
        .read(&[ReadValueId::new_value(NodeId::new(0, 2255u32))], TimestampsToReturn::Neither, 0.0)
        .await
        .ok()
        .and_then(|r| match r[0].value.clone() {
            Some(Variant::Array(a)) => a.values.iter().position(|v| matches!(v, Variant::String(s) if s.as_ref() == uri)),
            _ => None,
        })
        .unwrap_or_else(|| panic!("namespace {uri} not on server")) as u16
}

/// Subscribe to the tags; records the newest source timestamp per tag.
async fn subscribe(session: &Arc<Session>, ids: &Arc<Vec<NodeId>>, args: &Args, live: &Arc<Live>,
                   last: &Arc<Vec<AtomicI64>>, first: &Arc<Vec<AtomicI64>>) {
    let t = Instant::now();
    let n = ids.len();
    let per_sub = n.div_ceil(args.subs);
    for s in 0..args.subs {
        let (live2, last2, first2) = (live.clone(), last.clone(), first.clone());
        let sub_ix = s;
        let cb = DataChangeCallback::new(move |dv, item| {
            let tag = (item.client_handle() - 1) as usize;
            if !dv.status.unwrap_or(StatusCode::Good).is_good() {
                live2.not_good.fetch_add(1, Ordering::Relaxed);
            }
            if let Some(ts) = dv.source_timestamp {
                let t = ts.checked_ticks();
                last2[tag].fetch_max(t, Ordering::Relaxed);
                let _ = first2[tag].compare_exchange(i64::MAX, t, Ordering::Relaxed, Ordering::Relaxed);
                let lat = ((DateTime::now().checked_ticks() - t) / 10).max(0) as u64;
                live2.latency_us_sum.fetch_add(lat, Ordering::Relaxed);
                if live2.latency_us_max.fetch_max(lat, Ordering::Relaxed) < lat {
                    live2.max_tag.store(tag as u64, Ordering::Relaxed);
                }
                live2.per_sub[sub_ix].0.fetch_add(lat, Ordering::Relaxed);
                live2.per_sub[sub_ix].1.fetch_add(1, Ordering::Relaxed);
            }
            live2.notifications.fetch_add(1, Ordering::Relaxed);
        });
        let id = session.create_subscription(Duration::from_millis(args.publish_ms), 60, 10, 0, 0, true, cb).await
            .expect("create subscription");
        let lo = s * per_sub;
        let hi = ((s + 1) * per_sub).min(n);
        let mut tag = lo;
        while tag < hi {
            let end = (tag + 50_000).min(hi);
            let items: Vec<_> = (tag..end)
                .map(|t| MonitoredItemCreateRequest {
                    item_to_monitor: ReadValueId::new_value(ids[t].clone()),
                    monitoring_mode: MonitoringMode::Reporting,
                    requested_parameters: MonitoringParameters {
                        client_handle: t as u32 + 1,
                        sampling_interval: 0.0,
                        queue_size: 2,
                        discard_oldest: true,
                        ..Default::default()
                    },
                })
                .collect();
            let res = session.create_monitored_items(id, TimestampsToReturn::Both, items).await
                .expect("create monitored items");
            let bad = res.iter().filter(|r| !r.result.status_code.is_good()).count();
            if bad > 0 {
                warn!("{bad} monitored items failed, first: {}",
                      res.iter().find(|r| !r.result.status_code.is_good()).unwrap().result.status_code);
            }
            tag = end;
        }
    }
    info!("subscribed to {n} tags in {} subscriptions in {:.1} s", args.subs, t.elapsed().as_secs_f64());
}

fn report(live: &Live, secs: f64, since: &mut (u64, u64, u64), p: &plant::Plant) {
    let n = live.notifications.load(Ordering::Relaxed);
    let b = live.not_good.load(Ordering::Relaxed);
    let lat = live.latency_us_sum.load(Ordering::Relaxed);
    let dn = n - since.0;
    info!("{:.0} notifications/s | latency avg {:.0} ms max {:.0} ms | not good {}", dn as f64 / secs,
          if dn > 0 { (lat - since.2) as f64 / dn as f64 / 1000.0 } else { 0.0 },
          live.latency_us_max.swap(0, Ordering::Relaxed) as f64 / 1000.0, b - since.1);
    *since = (n, b, lat);
    let subs: Vec<String> = live.per_sub.iter().map(|(l, c)| {
        let (l, c) = (l.swap(0, Ordering::Relaxed), c.swap(0, Ordering::Relaxed));
        if c > 0 { format!("{:.1}", l as f64 / c as f64 / 1e6) } else { "-".into() }
    }).collect();
    info!("  latency avg per subscription (s): {} | max latency on {}", subs.join(" "),
          p.tags[live.max_tag.load(Ordering::Relaxed) as usize].path);
}

/// Read [start[k], end) per tag in batches; returns per tag the source timestamps.
async fn history(session: &Session, ids: &[NodeId], start: &[i64], end: i64, batch: usize, per_node: u32)
                 -> (Vec<Vec<i64>>, usize, StatusCode) {
    let mut out = vec![Vec::new(); ids.len()];
    let mut calls = 0;
    let mut worst = StatusCode::Good;
    // batches of tags with similar start times share one request from the earliest start; values before
    // a tag's own start are dropped below
    let mut order: Vec<usize> = (0..ids.len()).collect();
    order.sort_by_key(|&k| start[k]);
    let mut i = 0;
    while i < order.len() {
        let s = start[order[i]];
        let j = (i + batch).min(order.len());
        let details = ReadRawModifiedDetails {
            is_read_modified: false,
            start_time: DateTime::from(s),
            end_time: DateTime::from(end),
            num_values_per_node: per_node,
            return_bounds: false,
        };
        let mut pending: Vec<(usize, ByteString)> = order[i..j].iter().map(|&k| (k, ByteString::null())).collect();
        while !pending.is_empty() {
            let req: Vec<_> = pending.iter().map(|(k, cp)| HistoryReadValueId {
                node_id: ids[*k].clone(),
                index_range: Default::default(),
                data_encoding: Default::default(),
                continuation_point: cp.clone(),
            }).collect();
            let res = session.history_read(HistoryReadAction::ReadRawModifiedDetails(details.clone()),
                                           TimestampsToReturn::Both, false, &req).await.expect("history read");
            calls += 1;
            let mut next = Vec::new();
            for ((k, _), r) in pending.iter().zip(res) {
                if r.status_code.is_bad() {
                    worst = r.status_code;
                    continue;
                }
                if let Some(h) = r.history_data.inner_as::<HistoryData>() {
                    for dv in h.data_values.iter().flatten() {
                        if let Some(ts) = &dv.source_timestamp {
                            if ts.checked_ticks() >= start[*k] {
                                out[*k].push(ts.checked_ticks());
                            }
                        }
                    }
                }
                if !r.continuation_point.is_null() {
                    next.push((*k, r.continuation_point));
                }
            }
            pending = next;
        }
        i = j;
    }
    (out, calls, worst)
}

#[tokio::main]
async fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(tracing_subscriber::EnvFilter::try_from_default_env()
            .unwrap_or_else(|_| "info,opcua=warn".into()))
        .init();
    let args = Args::parse();
    let p = plant::load(&args.plant).unwrap_or_else(|e| panic!("{e}"));
    let n = if args.tags == 0 { p.tags.len() } else { args.tags.min(p.tags.len()) };
    // tags that are published every tick and change every tick (noisy fast signals)
    let fast: Vec<bool> = p.tags[..n].iter().enumerate().map(|(i, t)| {
        t.rate == plant::Rate::Fast && matches!(t.kind, plant::Kind::Pv | plant::Kind::Op | plant::Kind::Cv)
            && p.p(i).f("noise", 0.0) > 0.0
    }).collect();
    let live = Arc::new(Live {
        notifications: AtomicU64::new(0),
        not_good: AtomicU64::new(0),
        latency_us_sum: AtomicU64::new(0),
        latency_us_max: AtomicU64::new(0),
        max_tag: AtomicU64::new(0),
        per_sub: (0..args.subs).map(|_| (AtomicU64::new(0), AtomicU64::new(0))).collect(),
    });
    let last: Arc<Vec<AtomicI64>> = Arc::new((0..n).map(|_| AtomicI64::new(i64::MIN)).collect());
    let first: Arc<Vec<AtomicI64>> = Arc::new((0..n).map(|_| AtomicI64::new(i64::MAX)).collect());

    match args.cmd {
        Cmd::Subscribe { secs } => {
            let session = connect(&args.url).await;
            let ns = namespace(&session, &p.namespace).await;
            let ids = Arc::new(p.tags[..n].iter().map(|t| NodeId::new(ns, t.path.clone())).collect::<Vec<_>>());
            subscribe(&session, &ids, &args, &live, &last, &first).await;
            let mut since = (live.notifications.load(Ordering::Relaxed), 0, live.latency_us_sum.load(Ordering::Relaxed));
            for _ in 0..secs / 10 {
                tokio::time::sleep(Duration::from_secs(10)).await;
                report(&live, 10.0, &mut since, &p);
            }
            let _ = session.disconnect().await;
        }
        Cmd::Backfill { rounds, connected, gap, batch, per_node } => {
            let mut prev_last: Vec<i64> = vec![];
            for round in 1..=rounds {
                let session = connect(&args.url).await;
                let ns = namespace(&session, &p.namespace).await;
                let ids = Arc::new(p.tags[..n].iter().map(|t| NodeId::new(ns, t.path.clone())).collect::<Vec<_>>());
                for f in first.iter() {
                    f.store(i64::MAX, Ordering::Relaxed);
                }
                // subscribe first, so history only has to cover up to the first new live value
                subscribe(&session, &ids, &args, &live, &last, &first).await;
                let mut since = (live.notifications.load(Ordering::Relaxed), live.not_good.load(Ordering::Relaxed),
                                 live.latency_us_sum.load(Ordering::Relaxed));
                if round > 1 {
                    tokio::time::sleep(Duration::from_secs(3)).await; // first live values arrive
                    let end = DateTime::now().checked_ticks();
                    let start: Vec<i64> = prev_last.iter().map(|&t| if t == i64::MIN { end } else { t + 1 }).collect();
                    let t = Instant::now();
                    let (got, calls, worst) = history(&session, &ids, &start, end, batch, per_node).await;
                    let secs = t.elapsed().as_secs_f64();
                    let values: usize = got.iter().map(|g| g.len()).sum();
                    // fast noisy tags: one value per tick from the last live value before the gap up to
                    // the first live value after it
                    let (mut checked, mut holes, mut unordered, mut uncovered) = (0u64, 0u64, 0u64, 0u64);
                    let mut unchanged = 0u64;
                    let mut dt = i64::MAX;
                    for g in &got {
                        for w in g.windows(2) {
                            if w[1] > w[0] {
                                dt = dt.min(w[1] - w[0]);
                            }
                        }
                    }
                    for k in 0..n {
                        if !fast[k] || prev_last[k] == i64::MIN {
                            continue;
                        }
                        checked += 1;
                        let f = first[k].load(Ordering::Relaxed);
                        let mut seq = vec![prev_last[k]];
                        seq.extend(got[k].iter().copied().filter(|&x| x < f));
                        if f == prev_last[k] && got[k].is_empty() {
                            unchanged += 1; // nothing new published during the gap (deadband)
                            continue;
                        }
                        if f != i64::MAX {
                            seq.push(f);
                        } else {
                            uncovered += 1;
                        }
                        for w in seq.windows(2) {
                            if w[1] <= w[0] {
                                unordered += 1;
                            } else if w[1] - w[0] > dt * 3 / 2 {
                                holes += ((w[1] - w[0]) as f64 / dt as f64).round() as u64 - 1;
                            }
                        }
                    }
                    info!("round {round}: read the gap back for {n} tags in {secs:.1} s ({calls} calls, {:.0} values/s): \
                           {values} values, worst status {worst}; {checked} every-tick tags (exact with server --deadband 0): {holes} missing ticks, \
                           {unordered} out of order, {unchanged} unchanged, {uncovered} without a new live value",
                          values as f64 / secs);
                }
                tokio::time::sleep(Duration::from_secs(connected)).await;
                report(&live, connected as f64, &mut since, &p);
                let _ = session.disconnect().await;
                prev_last = last.iter().map(|x| x.load(Ordering::Relaxed)).collect();
                if round < rounds {
                    info!("round {round}: disconnected for {gap} s");
                    tokio::time::sleep(Duration::from_secs(gap)).await;
                }
            }
        }
    }
}
