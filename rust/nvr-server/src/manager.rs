//! The OPC UA side: address space (same NodeIds and metadata as the Python server), live values for
//! Read, client setpoint writes, and HistoryRead from the in-memory history.

use std::collections::hash_map::DefaultHasher;
use std::collections::HashMap;
use std::hash::{Hash, Hasher};
use std::sync::atomic::{AtomicI64, AtomicU64, AtomicU8, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

use async_trait::async_trait;
use opcua::nodes::{AccessLevel, EventNotifier, ObjectBuilder, ReferenceDirection, VariableBuilder};
use opcua::server::address_space::{add_namespaces, AddressSpace};
use opcua::server::diagnostics::NamespaceMetadata;
use opcua::server::node_manager::memory::InMemoryNodeManagerImpl;
use opcua::server::node_manager::{HistoryNode, ParsedReadValueId, RequestContext, ServerContext, WriteNode};
use opcua::server::{ContinuationPoint, SubscriptionCache};
use opcua::sync::RwLock as UaRwLock;
use opcua::types::{
    AttributeId, DataTypeId, DataValue, DateTime, EUInformation, ExtensionObject, HistoryData, Identifier,
    LocalizedText, NodeId, ObjectId, ObjectTypeId, QualifiedName, Range, ReadRawModifiedDetails, ReferenceTypeId,
    StatusCode, TimestampsToReturn, UAString, VariableTypeId, Variant,
};

use crate::dcs::{Changed, Dcs};
use crate::history::{History, TAG_MASK};
use crate::plant::{Kind, Plant};
use crate::sim::{BAD, UNCERTAIN};

/// UNECE Recommendation 20 common codes for EUInformation
const UNECE: [(&str, &str); 23] = [
    ("degC", "CEL"), ("barg", "BAR"), ("bar", "BAR"), ("mbar", "MBR"), ("m3/h", "MQH"), ("Nm3/h", "MQH"),
    ("A", "AMP"), ("mm/s", "C16"), ("um", "4H"), ("rpm", "RPM"), ("%", "P1"), ("-", "C62"), ("kW", "KWT"),
    ("MW", "MAW"), ("kg/m3", "KMQ"), ("ppm", "59"), ("t/h", "E18"), ("m3", "MTQ"), ("mg/Nm3", "GP"),
    ("MVAr", "MAR"), ("kV", "KVT"), ("Hz", "HTZ"), ("MWh", "MWH"),
];

pub fn status_of(q: u8) -> StatusCode {
    match q {
        BAD => StatusCode::BadSensorFailure,
        UNCERTAIN => StatusCode::UncertainSensorNotAccurate,
        _ => StatusCode::Good,
    }
}

fn path_hash(s: &str) -> u64 {
    let mut h = DefaultHasher::new();
    s.hash(&mut h);
    h.finish()
}

/// State shared between the publisher thread and the OPC UA services.
pub struct Shared {
    pub plant: Arc<Plant>,
    pub ns: OnceLock<u16>,
    pub metadata: bool,
    /// published value (f64 bits), quality and source time (DateTime ticks) per tag
    pub values: Vec<AtomicU64>,
    pub quality: Vec<AtomicU8>,
    pub source: Vec<AtomicI64>,
    pub node_ids: OnceLock<Vec<NodeId>>,
    by_hash: OnceLock<(HashMap<u64, u32>, HashMap<String, u32>)>,
    /// setpoint tag -> loop position
    pub sp_loop: HashMap<u32, u32>,
    /// setpoints written by clients since the last tick (loop position, value)
    pub sp_writes: Mutex<Vec<(usize, f64)>>,
    /// the link to a supervisory controller
    pub dcs: Dcs,
    pub history: History,
    /// most values one HistoryRead call returns over all its nodes; the rest gets continuation points
    pub history_max_values: usize,
}

impl Shared {
    pub fn new(plant: Arc<Plant>, metadata: bool, history: History, history_max_values: usize) -> Self {
        let n = plant.tags.len();
        let sp_loop = plant.loops.iter().enumerate().map(|(k, l)| (l[1], k as u32)).collect();
        Shared {
            values: plant.tags.iter().map(|t| AtomicU64::new(t.base.to_bits())).collect(),
            quality: (0..n).map(|_| AtomicU8::new(0)).collect(),
            source: (0..n).map(|_| AtomicI64::new(DateTime::now().checked_ticks())).collect(),
            dcs: Dcs::new(&plant.id),
            plant,
            ns: OnceLock::new(),
            metadata,
            node_ids: OnceLock::new(),
            by_hash: OnceLock::new(),
            sp_loop,
            sp_writes: Mutex::new(Vec::new()),
            history,
            history_max_values: history_max_values.max(1),
        }
    }

    pub fn ns(&self) -> u16 {
        *self.ns.get().unwrap()
    }

    pub fn data_value(&self, tag: usize, value: f64, q: u8, source: i64, server: DateTime) -> DataValue {
        let v = if self.plant.tags[tag].boolean { Variant::Boolean(value > 0.5) } else { Variant::Double(value) };
        DataValue {
            value: Some(v),
            status: Some(status_of(q)),
            source_timestamp: Some(DateTime::from(source)),
            server_timestamp: Some(server),
            ..Default::default()
        }
    }

    /// Tag of the link to a supervisory controller, of a NodeId in our namespace.
    fn dcs_of(&self, id: &NodeId) -> Option<usize> {
        if Some(&id.namespace) != self.ns.get() { None } else { self.dcs.tag_of(id) }
    }

    /// Tells the subscribers what changed on that link.
    pub fn notify_dcs(&self, subs: &SubscriptionCache, changed: Vec<Changed>) {
        let ids: Vec<NodeId> = changed.iter().map(|c| self.dcs.node_id(self.ns(), c.0)).collect();
        subs.notify_data_change(changed.into_iter().zip(&ids).map(|((_, v), id)| (v, id, AttributeId::Value)));
    }

    /// Tag index of a NodeId in our namespace.
    pub fn tag_of(&self, id: &NodeId) -> Option<usize> {
        if Some(&id.namespace) != self.ns.get() {
            return None;
        }
        let Identifier::String(s) = &id.identifier else { return None };
        let s = s.as_ref();
        let (main, extra) = self.by_hash.get()?;
        if let Some(&t) = main.get(&path_hash(s)) {
            if self.plant.tags[t as usize].path == s {
                return Some(t as usize);
            }
        }
        extra.get(s).map(|&t| t as usize)
    }

    fn index_paths(&self) {
        let mut main = HashMap::with_capacity(self.plant.tags.len());
        let mut extra = HashMap::new();
        for (i, t) in self.plant.tags.iter().enumerate() {
            if let Some(prev) = main.insert(path_hash(&t.path), i as u32) {
                // hash collision: keep both findable
                main.insert(path_hash(&t.path), prev);
                extra.insert(t.path.clone(), i as u32);
            }
        }
        self.by_hash.set((main, extra)).ok();
    }
}

fn eu_info(eu: &str) -> EUInformation {
    let unit_id = UNECE.iter().find(|u| u.0 == eu).map(|u| u.1.bytes().fold(0i32, |a, c| (a << 8) | c as i32))
        .unwrap_or(-1);
    EUInformation {
        namespace_uri: UAString::from("http://www.opcfoundation.org/UA/units/un/cefact"),
        unit_id,
        display_name: LocalizedText::new("", eu),
        description: LocalizedText::new("", eu),
    }
}

fn property(space: &mut AddressSpace, ns: u16, parent: &NodeId, parent_path: &str, name: &str, dtype: DataTypeId,
            value: Variant) {
    VariableBuilder::new(&NodeId::new(ns, format!("{parent_path}.{name}")), QualifiedName::new(0, name), name)
        .data_type(dtype)
        .value(value)
        .has_type_definition(VariableTypeId::PropertyType)
        .property_of(parent.clone())
        .insert(space);
}

/// Plant/Area/Unit/Equipment objects and tag variables, as the Python server builds them.
pub fn build_address_space(sh: &Shared, ns: u16, space: &mut AddressSpace) {
    let p = &sh.plant;
    let qn = |s: &str| QualifiedName::new(ns, s);
    let obj = |space: &mut AddressSpace, id: &NodeId, name: &str, display: &str, desc: &str, parent: &NodeId,
               organizes: bool| {
        let b = ObjectBuilder::new(id, qn(name), display)
            .description(desc)
            .event_notifier(EventNotifier::SUBSCRIBE_TO_EVENTS)
            .has_type_definition(ObjectTypeId::BaseObjectType);
        let b = if organizes { b.organized_by(parent.clone()) } else { b.component_of(parent.clone()) };
        b.insert(space);
    };
    let root = NodeId::new(ns, p.id.clone());
    obj(space, &root, &p.id, &p.name, &p.name, &ObjectId::ObjectsFolder.into(), true);
    // the Server object forwards events from everything below the plant
    space.insert_reference(&ObjectId::Server.into(), &root, ReferenceTypeId::HasNotifier);
    sh.dcs.build(ns, &root, space);
    let mut ids = Vec::with_capacity(p.tags.len());
    for a in &p.areas {
        let an = NodeId::new(ns, a.path.clone());
        obj(space, &an, &a.id, &format!("{} {}", a.id, a.name), &a.name, &root, false);
        for u in &p.units[a.units.start as usize..a.units.end as usize] {
            let un = NodeId::new(ns, u.path.clone());
            obj(space, &un, &u.id, &format!("{} {}", u.id, u.name), &u.name, &an, false);
            for e in &p.equipment[u.equipment.start as usize..u.equipment.end as usize] {
                let en = NodeId::new(ns, e.path.clone());
                obj(space, &en, &e.id, &e.id, &e.name, &un, false);
                for ti in e.tags.clone() {
                    let t = &p.tags[ti as usize];
                    let pr = p.p(ti as usize);
                    let id = NodeId::new(ns, t.path.clone());
                    let desc = if pr.eu.is_empty() { pr.desc.clone() } else { format!("{} [{}]", pr.desc, pr.eu) };
                    let (dtype, value, typedef) = if t.boolean {
                        (DataTypeId::Boolean, Variant::Boolean(t.base > 0.5),
                         if sh.metadata { VariableTypeId::TwoStateDiscreteType } else { VariableTypeId::BaseDataVariableType })
                    } else {
                        (DataTypeId::Double, Variant::Double(t.base),
                         if sh.metadata { VariableTypeId::AnalogItemType } else { VariableTypeId::BaseDataVariableType })
                    };
                    let mut access = AccessLevel::CURRENT_READ | AccessLevel::HISTORY_READ;
                    if t.kind == Kind::Sp {
                        access |= AccessLevel::CURRENT_WRITE;
                    }
                    VariableBuilder::new(&id, qn(&t.name), t.name.as_str())
                        .description(desc)
                        .data_type(dtype)
                        .value(value)
                        .access_level(access)
                        .user_access_level(access)
                        .historizing(true)
                        .has_type_definition(typedef)
                        .component_of(en.clone())
                        .insert(space);
                    if sh.metadata {
                        if t.kind == Kind::Sp {
                            // setpoints hold their value until changed: declare them as stepped for history
                            let hc = NodeId::new(ns, format!("{}.HA Configuration", t.path));
                            ObjectBuilder::new(&hc, QualifiedName::new(0, "HA Configuration"), "HA Configuration")
                                .has_type_definition(ObjectTypeId::HistoricalDataConfigurationType)
                                .reference(id.clone(), ReferenceTypeId::HasHistoricalConfiguration,
                                           ReferenceDirection::Inverse)
                                .insert(space);
                            property(space, ns, &hc, &format!("{}.HA Configuration", t.path), "Stepped",
                                     DataTypeId::Boolean, Variant::Boolean(true));
                        }
                        if t.boolean {
                            for (name, txt) in [("TrueState", "Running"), ("FalseState", "Stopped")] {
                                property(space, ns, &id, &t.path, name, DataTypeId::LocalizedText,
                                         Variant::from(LocalizedText::new("", txt)));
                            }
                        } else {
                            property(space, ns, &id, &t.path, "EURange", DataTypeId::Range,
                                     Variant::from(ExtensionObject::from_message(Range { low: pr.lo, high: pr.hi })));
                            property(space, ns, &id, &t.path, "EngineeringUnits", DataTypeId::EUInformation,
                                     Variant::from(ExtensionObject::from_message(eu_info(&pr.eu))));
                        }
                    }
                    ids.push(id);
                }
            }
        }
    }
    sh.node_ids.set(ids).ok();
    sh.index_paths();
}

#[derive(Clone, Copy)]
struct HistCp {
    /// next DateTime ticks to read (inclusive) and the bound (exclusive) in the read direction
    next: i64,
    stop: i64,
    forward: bool,
}

pub struct NvrManager {
    pub shared: Arc<Shared>,
    pub ns: NamespaceMetadata,
}

impl NvrManager {
    pub fn build(shared: Arc<Shared>, context: &ServerContext, space: &mut AddressSpace) -> Self {
        let uri = shared.plant.namespace.clone();
        let ns = add_namespaces(context, space, &[uri.as_str()])[0];
        shared.ns.set(ns).ok();
        let t = std::time::Instant::now();
        build_address_space(&shared, ns, space);
        tracing::info!("Built address space: {} tags, {} equipment in {:.1} s (namespace {ns})", shared.plant.tags.len(),
                       shared.plant.equipment.len(), t.elapsed().as_secs_f64());
        NvrManager {
            shared,
            ns: NamespaceMetadata {
                namespace_uri: uri,
                namespace_index: ns,
                is_namespace_subset: Some(false),
                ..Default::default()
            },
        }
    }
}

#[async_trait]
impl InMemoryNodeManagerImpl for NvrManager {
    async fn init(&self, _space: &mut AddressSpace, _context: ServerContext) {}

    fn name(&self) -> &str {
        "nvr"
    }

    fn namespaces(&self) -> Vec<NamespaceMetadata> {
        vec![self.ns.clone()]
    }

    async fn read_values(&self, context: &RequestContext, space: &UaRwLock<AddressSpace>, nodes: &[&ParsedReadValueId],
                         max_age: f64, ttr: TimestampsToReturn) -> Vec<DataValue> {
        let sh = &self.shared;
        let now = DateTime::now();
        let mut out = Vec::with_capacity(nodes.len());
        let mut others = Vec::new();
        for (k, n) in nodes.iter().enumerate() {
            match (n.attribute_id, sh.tag_of(&n.node_id)) {
                (AttributeId::Value, Some(t)) => out.push(sh.data_value(
                    t,
                    f64::from_bits(sh.values[t].load(Ordering::Relaxed)),
                    sh.quality[t].load(Ordering::Relaxed),
                    sh.source[t].load(Ordering::Relaxed),
                    now,
                )),
                (AttributeId::Value, None) if sh.dcs_of(&n.node_id).is_some() => {
                    out.push(sh.dcs_of(&n.node_id).map(|i| sh.dcs.read(i)).unwrap_or_default());
                }
                _ => {
                    out.push(DataValue::default());
                    others.push(k);
                }
            }
        }
        if !others.is_empty() {
            let space = space.read();
            for k in others {
                out[k] = space.read(context, nodes[k], max_age, ttr);
            }
        }
        out
    }

    async fn write(&self, context: &RequestContext, _space: &UaRwLock<AddressSpace>,
                   nodes: &mut [&mut WriteNode]) -> Result<(), StatusCode> {
        let sh = &self.shared;
        let mut changed = Vec::new();
        for n in nodes.iter_mut() {
            let w = n.value();
            if let Some(i) = sh.dcs_of(&w.node_id) {
                let whole = w.attribute_id == AttributeId::Value
                    && matches!(w.index_range, opcua::types::NumericRange::None);
                let done = match &w.value.value {
                    _ if !whole => Err(StatusCode::BadNotWritable),
                    Some(v) => sh.dcs.write(i, v),
                    None => Err(StatusCode::BadTypeMismatch),
                };
                match done {
                    Ok(changed) => {
                        sh.notify_dcs(&context.subscriptions, changed);
                        n.set_status(StatusCode::Good);
                    }
                    Err(e) => n.set_status(e),
                }
                continue;
            }
            let Some(tag) = sh.tag_of(&w.node_id) else {
                n.set_status(StatusCode::BadNodeIdUnknown);
                continue;
            };
            let Some(&pos) = sh.sp_loop.get(&(tag as u32)) else {
                n.set_status(StatusCode::BadNotWritable);
                continue;
            };
            if w.attribute_id != AttributeId::Value || !matches!(w.index_range, opcua::types::NumericRange::None) {
                n.set_status(StatusCode::BadNotWritable);
                continue;
            }
            let v = match &w.value.value {
                Some(Variant::Double(v)) => *v,
                Some(Variant::Float(v)) => *v as f64,
                Some(Variant::Int32(v)) => *v as f64,
                Some(Variant::Int64(v)) => *v as f64,
                _ => {
                    n.set_status(StatusCode::BadTypeMismatch);
                    continue;
                }
            };
            sh.sp_writes.lock().unwrap().push((pos as usize, v));
            sh.values[tag].store(v.to_bits(), Ordering::Relaxed);
            sh.source[tag].store(DateTime::now().checked_ticks(), Ordering::Relaxed);
            changed.push(tag);
            n.set_status(StatusCode::Good);
        }
        if !changed.is_empty() {
            let ids = sh.node_ids.get().unwrap();
            let now = DateTime::now();
            context.subscriptions.notify_data_change(changed.iter().map(|&t| {
                (sh.data_value(t, f64::from_bits(sh.values[t].load(Ordering::Relaxed)), 0,
                               sh.source[t].load(Ordering::Relaxed), now), &ids[t], AttributeId::Value)
            }));
        }
        Ok(())
    }

    async fn history_read_raw_modified(&self, _context: &RequestContext, details: &ReadRawModifiedDetails,
                                       nodes: &mut [&mut &mut HistoryNode], _ttr: TimestampsToReturn)
                                       -> Result<(), StatusCode> {
        let sh = &self.shared;
        if details.is_read_modified {
            for n in nodes.iter_mut() {
                n.set_status(StatusCode::BadHistoryOperationUnsupported);
            }
            return Ok(());
        }
        let per_node = match details.num_values_per_node {
            0 => usize::MAX,
            n => n as usize,
        };
        // Part 11: start inclusive, end exclusive here; without a start, read backwards from the end
        let (sn, en) = (details.start_time.is_null(), details.end_time.is_null());
        let (s, e) = (details.start_time.checked_ticks(), details.end_time.checked_ticks());
        let default = match (sn, en) {
            (false, true) => HistCp { next: s, stop: i64::MAX, forward: true },
            (true, false) => HistCp { next: e - 1, stop: i64::MIN, forward: false },
            (false, false) if s <= e => HistCp { next: s, stop: e, forward: true },
            (false, false) => HistCp { next: s, stop: e, forward: false },
            (true, true) => {
                for n in nodes.iter_mut() {
                    n.set_status(StatusCode::BadHistoryOperationInvalid);
                }
                return Ok(());
            }
        };
        let frames = sh.history.snapshot();
        let now = DateTime::now();
        // A reply must fit the message size the client negotiated, also when it asks for every value
        // (numValuesPerNode 0). Part 11 lets the server return fewer values with a continuation point,
        // so stop at a total budget per call. The first node with data always gets values, so every
        // call makes progress.
        let mut budget = sh.history_max_values;
        for node in nodes.iter_mut() {
            let Some(tag) = sh.tag_of(node.node_id()) else {
                node.set_status(StatusCode::BadNodeIdUnknown);
                continue;
            };
            let cp = match node.continuation_point() {
                Some(c) => match c.get::<HistCp>() {
                    Some(c) => *c,
                    None => {
                        node.set_status(StatusCode::BadContinuationPointInvalid);
                        continue;
                    }
                },
                None => default,
            };
            if budget == 0 {
                // nothing read: hand back where this node starts so the client asks again
                node.set_next_continuation_point(Some(ContinuationPoint::new(Box::new(cp))));
                node.set_status(StatusCode::Good);
                node.set_result(HistoryData { data_values: Some(Vec::new()) });
                continue;
            }
            let limit = per_node.min(budget);
            let in_range = |t: i64| if cp.forward { t >= cp.next && t < cp.stop } else { t <= cp.next && t > cp.stop };
            // samples (source time, frame, position) in read order
            let lab = sh.plant.tags[tag].kind == Kind::Lv;
            let mut hits: Vec<(i64, usize, usize)> = Vec::new();
            if lab {
                // lab values are published long after their sample time: search every frame
                for (fi, f) in frames.iter().enumerate() {
                    if let Some(pos) = f.find(tag as u32) {
                        let t = f.source_time(pos);
                        if in_range(t) {
                            hits.push((t, fi, pos));
                        }
                    }
                }
                hits.sort_by_key(|h| h.0);
                if !cp.forward {
                    hits.reverse();
                }
            } else {
                let lo = frames.partition_point(|f| f.time < if cp.forward { cp.next } else { cp.stop.saturating_add(1) });
                let hi = frames.partition_point(|f| f.time < if cp.forward { cp.stop } else { cp.next.saturating_add(1) });
                let range: Box<dyn Iterator<Item = usize>> = if cp.forward { Box::new(lo..hi.max(lo)) } else {
                    Box::new((lo..hi.max(lo)).rev())
                };
                for fi in range {
                    if let Some(pos) = frames[fi].find(tag as u32) {
                        hits.push((frames[fi].time, fi, pos));
                        if hits.len() > limit {
                            break;
                        }
                    }
                }
            }
            let next = hits.get(limit).map(|h| h.0);
            let values: Vec<DataValue> = hits.iter().take(limit).map(|&(t, fi, pos)| {
                let f = &frames[fi];
                sh.data_value(tag, f.vals[pos], (f.tags[pos] >> 30) as u8, t, now)
            }).collect();
            budget -= values.len();
            node.set_next_continuation_point(next.map(|n| ContinuationPoint::new(Box::new(HistCp { next: n, ..cp }))));
            node.set_status(if values.is_empty() { StatusCode::GoodNoData } else { StatusCode::Good });
            node.set_result(HistoryData { data_values: Some(values) });
        }
        let _ = TAG_MASK;
        Ok(())
    }
}
