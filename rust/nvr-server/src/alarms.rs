//! Simulated alarms, warnings and messages published as OPC UA events, ported from simulator/alarms.py.
//!
//! Conditions (Part 9 style fields on the event):
//!   * limit alarms    LL/L/H/HH on sensor and loop PVs, with deadband (ExclusiveLimitAlarmType)
//!   * trip alarms     a status tag (running feedback) went to stopped (AlarmConditionType)
//!   * sensor alarms   a PV has bad quality (AlarmConditionType)
//! Plain events: warnings and operator messages (BaseEventType).
//!
//! Process upsets push a random PV outside its normal band for a while, so the alarm follows from the
//! published value. Acknowledgement is simulated a little after activation. Every event is emitted on
//! the equipment, unit, area, plant and Server objects, so clients can watch any level.

use std::collections::HashMap;

use opcua::nodes::Event;
use opcua::server::SubscriptionCache;
use opcua::types::{
    event_field::EventField, AttributeId, ByteString, DateTime, LocalizedText, NodeId, NumericRange, ObjectId,
    ObjectTypeId, QualifiedName, StatusCode, TimeZoneDataType, UAString, Variant,
};
use rand::rngs::SmallRng;
use rand::{Rng, SeedableRng};
use rand_distr::{Distribution, Poisson};
use tracing::info;

use crate::plant::{Kind, Plant};
use crate::sim::{Sim, BAD};

pub const LIMIT_H: f64 = 0.10;
pub const LIMIT_HH: f64 = 0.18;

const WARNINGS: [&str; 5] = [
    "Strainer differential pressure trending high on {eq}",
    "Maintenance window starts in 30 minutes on {eq}",
    "{eq} approaching service interval",
    "Analyzer calibration overdue on {eq}",
    "Vibration trend increasing on {eq}",
];
const MESSAGES: [&str; 5] = [
    "Operator took manual control of {eq}",
    "Lab sample received for {eq}",
    "{eq} returned to automatic control",
    "Shift handover completed in {unit}",
    "Setpoint change confirmed on {eq}",
];

fn sev(name: &str) -> u16 {
    match name {
        "HH" | "LL" => 800,
        "H" | "L" => 500,
        "trip" => 700,
        "sensor" => 300,
        "warning" => 400,
        _ => 100,
    }
}

fn level_name(l: i8) -> &'static str {
    match l {
        2 => "HH",
        1 => "H",
        -1 => "L",
        _ => "LL",
    }
}

fn level_text(l: i8) -> &'static str {
    match l {
        2 => "High high",
        1 => "High",
        -1 => "Low",
        _ => "Low low",
    }
}

/// Limit alarm settings [HH, H, L, LL]; a limit on or beyond the range edge is disabled (+-inf).
pub fn limit_levels(base: f64, lo: f64, hi: f64) -> [f64; 4] {
    let span = hi - lo;
    let (hh, h, l, ll) = (base + LIMIT_HH * span, base + LIMIT_H * span, base - LIMIT_H * span, base - LIMIT_HH * span);
    [
        if hh < hi { hh } else { f64::INFINITY },
        if h < hi { h } else { f64::INFINITY },
        if l > lo { l } else { f64::NEG_INFINITY },
        if ll > lo { ll } else { f64::NEG_INFINITY },
    ]
}

/// Python's "{:.4g}".
pub fn g4(v: f64) -> String {
    if v == 0.0 || !v.is_finite() {
        return format!("{v}");
    }
    let exp = v.abs().log10().floor() as i32;
    let s = if !(-4..4).contains(&exp) {
        let s = format!("{:.3e}", v);
        let (m, e) = s.split_once('e').unwrap();
        let m = if m.contains('.') { m.trim_end_matches('0').trim_end_matches('.') } else { m };
        let e: i32 = e.parse().unwrap();
        format!("{m}e{}{:02}", if e < 0 { '-' } else { '+' }, e.abs())
    } else {
        let s = format!("{:.*}", (3 - exp).max(0) as usize, v);
        if s.contains('.') { s.trim_end_matches('0').trim_end_matches('.').to_owned() } else { s }
    };
    s
}

struct ConditionFields {
    name: String,
    id: NodeId,
    retain: bool,
    active: bool,
    acked: bool,
    transition: DateTime,
    limit_state: Option<String>,
}

/// One event, with the condition fields for alarms. Fields are matched by browse name, so select
/// clauses on BaseEventType, ConditionType, AlarmConditionType or ExclusiveLimitAlarmType all work.
pub struct NvrEvent {
    event_id: ByteString,
    event_type: NodeId,
    source_node: NodeId,
    source_name: UAString,
    time: DateTime,
    message: LocalizedText,
    severity: u16,
    condition: Option<ConditionFields>,
}

fn text(s: &str) -> Variant {
    Variant::from(LocalizedText::new("", s))
}

impl EventField for NvrEvent {
    fn get_value(&self, attribute_id: AttributeId, _index_range: &NumericRange, path: &[QualifiedName]) -> Variant {
        if attribute_id == AttributeId::NodeId && path.is_empty() {
            // ConditionId
            return self.condition.as_ref().map(|c| Variant::from(c.id.clone())).unwrap_or(Variant::Empty);
        }
        if attribute_id != AttributeId::Value || path.is_empty() || path.iter().any(|q| q.namespace_index != 0) {
            return Variant::Empty;
        }
        let names: Vec<&str> = path.iter().map(|q| q.name.as_ref()).collect();
        match names.as_slice() {
            ["EventId"] => Variant::from(self.event_id.clone()),
            ["EventType"] => Variant::from(self.event_type.clone()),
            ["SourceNode"] => Variant::from(self.source_node.clone()),
            ["SourceName"] => Variant::from(self.source_name.clone()),
            ["Time"] | ["ReceiveTime"] => Variant::from(self.time),
            ["LocalTime"] => Variant::from(opcua::types::ExtensionObject::from_message(TimeZoneDataType {
                offset: 0,
                daylight_saving_in_offset: false,
            })),
            ["Message"] => Variant::from(self.message.clone()),
            ["Severity"] => Variant::from(self.severity),
            _ => {
                let Some(c) = &self.condition else { return Variant::Empty };
                match names.as_slice() {
                    ["ConditionName"] => Variant::from(UAString::from(c.name.as_str())),
                    ["Retain"] => Variant::from(c.retain),
                    ["Quality"] => Variant::from(StatusCode::Good),
                    ["BranchId"] => Variant::from(NodeId::null()),
                    ["EnabledState"] => text("Enabled"),
                    ["EnabledState", "Id"] => Variant::from(true),
                    ["ActiveState"] => text(if c.active { "Active" } else { "Inactive" }),
                    ["ActiveState", "Id"] => Variant::from(c.active),
                    ["ActiveState", "TransitionTime"] => Variant::from(c.transition),
                    ["AckedState"] => text(if c.acked { "Acknowledged" } else { "Unacknowledged" }),
                    ["AckedState", "Id"] => Variant::from(c.acked),
                    ["ConfirmedState"] => text("Confirmed"),
                    ["ConfirmedState", "Id"] => Variant::from(true),
                    ["SuppressedOrShelved"] => Variant::from(false),
                    ["LimitState", "CurrentState"] => c.limit_state.as_deref().map(text).unwrap_or(Variant::Empty),
                    _ => Variant::Empty,
                }
            }
        }
    }
}

impl Event for NvrEvent {
    fn get_field(&self, _type_definition_id: &NodeId, attribute_id: AttributeId, index_range: &NumericRange,
                 browse_path: &[QualifiedName]) -> Variant {
        self.get_value(attribute_id, index_range, browse_path)
    }
    fn time(&self) -> &DateTime {
        &self.time
    }
    fn event_type_id(&self) -> &NodeId {
        &self.event_type
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Hash)]
enum CKey {
    Limit,
    Sensor,
    Trip,
}

impl CKey {
    fn name(self) -> &'static str {
        match self {
            CKey::Limit => "limit",
            CKey::Sensor => "sensor",
            CKey::Trip => "trip",
        }
    }
}

struct Cond {
    active: bool,
    acked: bool,
    ack_at: f64,
    last: Option<(String, String, u16, String)>, // name, message, severity, state text
}

struct Upset {
    pos: usize,
    offset: f64,
    t0: f64,
    ramp: f64,
    hold: f64,
}

pub struct AlarmEngine {
    ns: u16,
    rng: SmallRng,
    dt: f64,
    pub a_idx: Vec<usize>,
    lim: Vec<[f64; 4]>,
    deadband: Vec<f64>,
    a_state: Vec<i8>,
    a_bad: Vec<bool>,
    t_idx: Vec<usize>,
    t_state: Vec<bool>,
    upset_rate: f64,
    msg_rate: f64,
    upsets: Vec<Upset>,
    conditions: HashMap<(usize, CKey), Cond>,
    pub events: u64,
    pub active_count: usize,
}

impl AlarmEngine {
    pub fn new(plant: &Plant, sim: &Sim, ns: u16, seed: u64, upsets_per_hour: f64, messages_per_hour: f64) -> Self {
        let loop_pv: std::collections::HashSet<usize> = plant.loops.iter().map(|l| l[0] as usize).collect();
        // limit alarms on sensor and loop PVs (not on valve positions, which follow their loop's output)
        let a_idx: Vec<usize> = (0..plant.tags.len())
            .filter(|&i| (plant.tags[i].kind == Kind::Pv || loop_pv.contains(&i)) && plant.p(i).s("tracks").is_none())
            .collect();
        let lim = a_idx.iter().map(|&i| limit_levels(plant.tags[i].base, sim.lo[i], sim.hi[i])).collect();
        let deadband = a_idx.iter().map(|&i| 0.01 * sim.span[i]).collect();
        let t_idx: Vec<usize> = (0..plant.tags.len()).filter(|&i| plant.tags[i].kind == Kind::Status).collect();
        let kilo = a_idx.len() as f64 / 1000.0;
        let e = AlarmEngine {
            ns,
            rng: SmallRng::seed_from_u64(seed.wrapping_add(1)),
            dt: sim.dt,
            a_state: vec![0; a_idx.len()],
            a_bad: vec![false; a_idx.len()],
            t_state: vec![false; t_idx.len()],
            lim,
            deadband,
            t_idx,
            upset_rate: upsets_per_hour * kilo / 3600.0,
            msg_rate: messages_per_hour * kilo / 3600.0,
            upsets: Vec::new(),
            conditions: HashMap::new(),
            events: 0,
            active_count: 0,
            a_idx,
        };
        info!("Alarms: {} limit-alarm tags, {} trip tags, ~{:.1} upsets/h, ~{:.1} messages/h", e.a_idx.len(),
              e.t_idx.len(), e.upset_rate * 3600.0, e.msg_rate * 3600.0);
        e
    }

    fn poisson(&mut self, lambda: f64) -> u64 {
        if lambda <= 0.0 {
            return 0;
        }
        Poisson::new(lambda).map(|p| p.sample(&mut self.rng) as u64).unwrap_or(0)
    }

    /// Called after sim.step and before publishing: shifts the published PV values.
    pub fn apply_upsets(&mut self, now: f64, sim: &mut Sim) {
        if self.upset_rate > 0.0 && !self.a_idx.is_empty() {
            for _ in 0..self.poisson(self.upset_rate * self.dt) {
                let pos = self.rng.random_range(0..self.a_idx.len());
                let span = sim.span[self.a_idx[pos]];
                let sign = if self.rng.random::<bool>() { 1.0 } else { -1.0 };
                let offset = sign * self.rng.random_range(0.12..0.25) * span;
                let ramp = self.rng.random_range(20.0..90.0);
                let hold = self.rng.random_range(60.0..600.0);
                self.upsets.push(Upset { pos, offset, t0: now, ramp, hold });
            }
        }
        if self.upsets.is_empty() {
            return;
        }
        let a_idx = &self.a_idx;
        self.upsets.retain(|u| {
            let age = now - u.t0;
            let total = 2.0 * u.ramp + u.hold;
            if age >= total {
                return false;
            }
            let f = (age / u.ramp).min(1.0).min((total - age) / u.ramp);
            let i = a_idx[u.pos];
            if sim.quality[i] != BAD {
                sim.out[i] = (sim.out[i] + f * u.offset).clamp(sim.lo[i], sim.hi[i]);
            }
            true
        });
        sim.calc(); // calculated values follow the shifted inputs
    }

    fn emit(&mut self, plant: &Plant, subs: &SubscriptionCache, ev: NvrEvent, eq: usize) {
        self.events += 1;
        let e = &plant.equipment[eq];
        let u = &plant.units[e.unit as usize];
        let a = &plant.areas[u.area as usize];
        let ns = self.ns;
        let chain = [NodeId::new(ns, e.path.clone()), NodeId::new(ns, u.path.clone()), NodeId::new(ns, a.path.clone()),
                     NodeId::new(ns, plant.id.clone()), ObjectId::Server.into()];
        subs.notify_events(chain.iter().map(|n| (&ev as &dyn Event, n)));
    }

    fn new_event(&self, event_type: ObjectTypeId, source: NodeId, source_name: &str, message: String, severity: u16)
                 -> NvrEvent {
        NvrEvent {
            event_id: ByteString::from(uuid::Uuid::new_v4().simple().to_string().into_bytes()),
            event_type: event_type.into(),
            source_node: source,
            source_name: UAString::from(source_name),
            time: DateTime::now(),
            message: LocalizedText::new("", &message),
            severity,
            condition: None,
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn condition_event(&mut self, plant: &Plant, subs: &SubscriptionCache, tag: usize, key: CKey, name: &str,
                       message: String, severity: u16, state_text: &str, now: f64, active: bool, new: bool) {
        let ack_delay = self.rng.random_range(5.0..180.0);
        let c = self.conditions.entry((tag, key)).or_insert(Cond { active: false, acked: true, ack_at: 0.0, last: None });
        if new {
            c.acked = false;
            c.ack_at = now + ack_delay;
        }
        c.active = active;
        let (acked, retain) = (c.acked, c.active || !c.acked);
        c.last = Some((name.to_owned(), message.clone(), severity, state_text.to_owned()));
        let t = &plant.tags[tag];
        let ty = if key == CKey::Limit { ObjectTypeId::ExclusiveLimitAlarmType } else { ObjectTypeId::AlarmConditionType };
        let mut ev = self.new_event(ty, NodeId::new(self.ns, t.path.clone()), &t.name, message, severity);
        ev.condition = Some(ConditionFields {
            name: name.to_owned(),
            id: NodeId::new(self.ns, format!("{}.{}", t.path, key.name())),
            retain,
            active,
            acked,
            transition: ev.time,
            limit_state: Some(state_text.to_owned()),
        });
        self.emit(plant, subs, ev, t.equipment as usize);
        if !retain {
            self.conditions.remove(&(tag, key));
        }
    }

    pub fn step(&mut self, now: f64, plant: &Plant, sim: &Sim, subs: &SubscriptionCache) {
        // limit alarms with deadband, evaluated on the published value
        for p in 0..self.a_idx.len() {
            let i = self.a_idx[p];
            let (v, st, db, l) = (sim.out[i], self.a_state[p], self.deadband[p], self.lim[p]);
            let bad = sim.quality[i] == BAD;
            let level: i8 = if bad {
                st // no limit alarm decisions on a failed signal
            } else if v >= l[0] - db * (st == 2) as i8 as f64 {
                2
            } else if v >= l[1] - db * (st >= 1) as i8 as f64 {
                1
            } else if v <= l[3] + db * (st == -2) as i8 as f64 {
                -2
            } else if v <= l[2] + db * (st <= -1) as i8 as f64 {
                -1
            } else {
                0
            };
            if level != st {
                self.limit_change(plant, subs, p, st, level, v, now);
                self.a_state[p] = level;
            }
            // sensor failure
            if bad != self.a_bad[p] {
                let name = &plant.tags[i].name;
                if bad {
                    self.condition_event(plant, subs, i, CKey::Sensor, "Sensor failure", format!("{name} sensor failure"),
                                         sev("sensor"), "Bad", now, true, true);
                } else {
                    self.condition_event(plant, subs, i, CKey::Sensor, "Sensor failure", format!("{name} sensor restored"),
                                         sev("sensor"), "Normal", now, false, false);
                }
                self.a_bad[p] = bad;
            }
        }

        // trips
        for p in 0..self.t_idx.len() {
            let i = self.t_idx[p];
            let stopped = sim.out[i] < 0.5;
            if stopped != self.t_state[p] {
                let e = &plant.equipment[plant.tags[i].equipment as usize];
                let (state, word) = if stopped { ("Stopped", "stopped") } else { ("Running", "running") };
                self.condition_event(plant, subs, i, CKey::Trip, "Equipment stopped", format!("{} {} {word}", e.id, e.name),
                                     sev("trip"), state, now, stopped, stopped);
                self.t_state[p] = stopped;
            }
        }

        // warnings and operator messages
        if self.msg_rate > 0.0 && !plant.equipment.is_empty() {
            for _ in 0..self.poisson(self.msg_rate * self.dt) {
                let k = self.rng.random_range(0..plant.equipment.len());
                let warn = self.rng.random::<f64>() < 0.4;
                let list = if warn { &WARNINGS } else { &MESSAGES };
                let e = &plant.equipment[k];
                let msg = list[self.rng.random_range(0..list.len())]
                    .replace("{eq}", &e.id)
                    .replace("{unit}", &plant.units[e.unit as usize].id);
                let ev = self.new_event(ObjectTypeId::BaseEventType, NodeId::new(self.ns, e.path.clone()), &e.id, msg,
                                        sev(if warn { "warning" } else { "message" }));
                self.emit(plant, subs, ev, k);
            }
        }

        // simulated operator acknowledgement
        let due: Vec<(usize, CKey)> = self.conditions.iter()
            .filter(|(_, c)| !c.acked && now >= c.ack_at).map(|(k, _)| *k).collect();
        for (tag, key) in due {
            let c = self.conditions.get_mut(&(tag, key)).unwrap();
            c.acked = true;
            let active = c.active;
            if let Some((name, message, severity, state)) = c.last.clone() {
                self.condition_event(plant, subs, tag, key, &name, message, severity, &state, now, active, false);
            }
        }
        self.active_count = self.conditions.values().filter(|c| c.active).count();
    }

    #[allow(clippy::too_many_arguments)]
    fn limit_change(&mut self, plant: &Plant, subs: &SubscriptionCache, p: usize, old: i8, new: i8, value: f64, now: f64) {
        let i = self.a_idx[p];
        let t = &plant.tags[i];
        let eu = &plant.p(i).eu;
        if new == 0 {
            self.condition_event(plant, subs, i, CKey::Limit, "Limit alarm",
                                 format!("{} back to normal ({} {eu})", t.name, g4(value)), sev(level_name(old)), "Normal",
                                 now, false, false);
            return;
        }
        let limit = self.lim[p][match new { 2 => 0, 1 => 1, -1 => 2, _ => 3 }];
        self.condition_event(plant, subs, i, CKey::Limit, "Limit alarm",
                             format!("{} {} alarm: {} {eu} (limit {})", t.name, level_text(new).to_lowercase(), g4(value),
                                     g4(limit)),
                             sev(level_name(new)), level_text(new), now, true, old == 0 || new.abs() > old.abs());
    }
}

#[cfg(test)]
mod tests {
    use super::g4;

    #[test]
    fn python_g4() {
        assert_eq!(g4(321.94), "321.9");
        assert_eq!(g4(12.0), "12");
        assert_eq!(g4(0.0123456), "0.01235");
        assert_eq!(g4(12345.6), "1.235e+04");
        assert_eq!(g4(-3.5), "-3.5");
    }
}
