//! The control system's side of a supervisory controller: an external program that writes setpoints.
//!
//! The DCS counts a number up every second (FromDcs) and expects the controller to show that it is alive:
//! by returning that number (ToDcs), by a count of its own (Count) or by a changing bit (Toggle). When
//! none of the three has changed for 30 s, the link is lost and the DCS takes its loops back: Remote goes
//! false. It stays false until an operator gives the loops back, which takes a live link.
//!
//! Remote is a signal, not a lock: setpoints can be written in local too, as before. A controller reads it
//! and stops writing.

use std::sync::Mutex;
use std::time::{Duration, Instant};

use opcua::nodes::{AccessLevel, ObjectBuilder, VariableBuilder};
use opcua::server::address_space::AddressSpace;
use opcua::types::{
    DataTypeId, DataValue, DateTime, Identifier, NodeId, ObjectTypeId, QualifiedName, StatusCode, VariableTypeId,
    Variant,
};

/// How long the DCS waits for a sign of life.
const WAITS: Duration = Duration::from_secs(30);

const FROM: usize = 0;
const TO: usize = 1;
const COUNT: usize = 2;
const TOGGLE: usize = 3;
const REMOTE: usize = 4;
const LOST: usize = 5;

/// Name, description, and whether clients can write it.
const TAGS: [(&str, &str, bool); 6] = [
    ("FromDcs", "Number from the DCS, one up every second; the controller returns it in ToDcs", false),
    ("ToDcs", "The number from FromDcs, returned by the controller", true),
    ("Count", "A number that the controller counts up while it is alive", true),
    ("Toggle", "A bit that the controller changes while it is alive", true),
    ("Remote", "True: the controller may write setpoints. False: the operators have the loops", true),
    ("Lost", "True: no sign of life from the controller for 30 s", false),
];

struct State {
    values: [Variant; 6],
    times: [DateTime; 6],
    /// when the controller last showed a sign of life; None while the link is lost
    alive: Option<Instant>,
    stalled: bool,
}

pub struct Dcs {
    folder: String,
    state: Mutex<State>,
}

/// A changed tag: which one, and its new value.
pub type Changed = (usize, DataValue);

impl State {
    fn set(&mut self, i: usize, v: Variant, out: &mut Vec<Changed>) {
        if self.values[i] != v {
            self.values[i] = v;
            self.times[i] = DateTime::now();
            out.push((i, self.data_value(i)));
        }
    }

    fn data_value(&self, i: usize) -> DataValue {
        DataValue {
            value: Some(self.values[i].clone()),
            status: Some(StatusCode::Good),
            source_timestamp: Some(self.times[i]),
            server_timestamp: Some(DateTime::now()),
            ..Default::default()
        }
    }
}

impl Dcs {
    /// Starts in local with the link lost: nothing has shown a sign of life yet.
    pub fn new(plant: &str) -> Self {
        Dcs {
            folder: format!("{plant}.DCS"),
            state: Mutex::new(State {
                values: [
                    Variant::UInt32(0), Variant::UInt32(0), Variant::UInt32(0), Variant::Boolean(false),
                    Variant::Boolean(false), Variant::Boolean(true),
                ],
                times: [DateTime::now(); 6],
                alive: None,
                stalled: false,
            }),
        }
    }

    fn state(&self) -> std::sync::MutexGuard<'_, State> {
        self.state.lock().unwrap()
    }

    pub fn node_id(&self, ns: u16, i: usize) -> NodeId {
        NodeId::new(ns, format!("{}.{}", self.folder, TAGS[i].0))
    }

    pub fn build(&self, ns: u16, plant: &NodeId, space: &mut AddressSpace) {
        let folder = NodeId::new(ns, self.folder.clone());
        ObjectBuilder::new(&folder, QualifiedName::new(ns, "DCS"), "DCS")
            .description("Link to a supervisory controller")
            .has_type_definition(ObjectTypeId::BaseObjectType)
            .component_of(plant.clone())
            .insert(space);
        let s = self.state();
        for (i, (name, desc, writable)) in TAGS.iter().enumerate() {
            let mut access = AccessLevel::CURRENT_READ;
            if *writable {
                access |= AccessLevel::CURRENT_WRITE;
            }
            let dtype = match s.values[i] {
                Variant::Boolean(_) => DataTypeId::Boolean,
                _ => DataTypeId::UInt32,
            };
            VariableBuilder::new(&self.node_id(ns, i), QualifiedName::new(ns, *name), *name)
                .description(*desc)
                .data_type(dtype)
                .value(s.values[i].clone())
                .access_level(access)
                .user_access_level(access)
                .has_type_definition(VariableTypeId::BaseDataVariableType)
                .component_of(folder.clone())
                .insert(space);
        }
    }

    /// Which of the tags a node in the plant's namespace is.
    pub fn tag_of(&self, id: &NodeId) -> Option<usize> {
        let Identifier::String(s) = &id.identifier else { return None };
        let name = s.as_ref().strip_prefix(self.folder.as_str())?.strip_prefix('.')?;
        TAGS.iter().position(|t| t.0 == name)
    }

    pub fn read(&self, i: usize) -> DataValue {
        self.state().data_value(i)
    }

    /// A write from a client or from the console.
    pub fn write(&self, i: usize, v: &Variant) -> Result<Vec<Changed>, StatusCode> {
        if !TAGS[i].2 {
            return Err(StatusCode::BadNotWritable);
        }
        let mut s = self.state();
        if std::mem::discriminant(&s.values[i]) != std::mem::discriminant(v) {
            return Err(StatusCode::BadTypeMismatch);
        }
        if i == REMOTE && *v == Variant::Boolean(true) && s.alive.is_none() {
            return Err(StatusCode::BadInvalidState);
        }
        let mut out = Vec::new();
        s.set(i, v.clone(), &mut out);
        if matches!(i, TO | COUNT | TOGGLE) && !out.is_empty() {
            s.alive = Some(Instant::now());
            s.set(LOST, Variant::Boolean(false), &mut out);
        }
        Ok(out)
    }

    /// Once a second: counts up, and takes the loops back when the link is lost.
    pub fn step(&self, now: Instant) -> Vec<Changed> {
        let mut out = Vec::new();
        let mut s = self.state();
        if !s.stalled {
            let n = match s.values[FROM] {
                Variant::UInt32(n) => (n + 1) % 10_000,
                _ => 0,
            };
            s.set(FROM, Variant::UInt32(n), &mut out);
        }
        if s.alive.is_some_and(|t| now.saturating_duration_since(t) >= WAITS) {
            s.alive = None;
            s.set(LOST, Variant::Boolean(true), &mut out);
            if s.values[REMOTE] == Variant::Boolean(true) {
                tracing::warn!("DCS: no sign of life from the controller for {} s, loops taken back to local",
                               WAITS.as_secs());
                s.set(REMOTE, Variant::Boolean(false), &mut out);
            }
        }
        out
    }

    /// A command typed in the server's window: what changed, and the answer.
    pub fn command(&self, line: &str) -> (Vec<Changed>, String) {
        match line {
            "remote" => match self.write(REMOTE, &Variant::Boolean(true)) {
                Ok(c) => (c, "remote: the controller may write setpoints".into()),
                Err(_) => (Vec::new(), "still local: no sign of life from the controller".into()),
            },
            "local" => {
                (self.write(REMOTE, &Variant::Boolean(false)).unwrap_or_default(), "local: the operators have the loops".into())
            }
            "stall" => {
                self.state().stalled = true;
                (Vec::new(), "FromDcs stands still; `run` starts it again".into())
            }
            "run" => {
                self.state().stalled = false;
                (Vec::new(), "FromDcs counts".into())
            }
            "dcs" => {
                let s = self.state();
                let all: Vec<String> = TAGS.iter().zip(&s.values).map(|(t, v)| format!("{} {v:?}", t.0)).collect();
                (Vec::new(), all.join(", "))
            }
            _ => (Vec::new(), "commands: remote, local, stall (FromDcs stands still), run, dcs (print the tags)".into()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn is(d: &Dcs, i: usize) -> bool {
        d.state().values[i] == Variant::Boolean(true)
    }

    #[test]
    fn the_loops_are_taken_back_when_the_controller_goes_silent() {
        let d = Dcs::new("NVR");
        let on = Variant::Boolean(true);
        assert_eq!(d.write(REMOTE, &on), Err(StatusCode::BadInvalidState), "nothing is alive yet");
        d.write(TO, &Variant::UInt32(7)).unwrap();
        assert!(!is(&d, LOST));
        d.write(REMOTE, &on).unwrap();
        d.step(Instant::now() + WAITS / 2);
        assert!(is(&d, REMOTE));
        // the same number again is no sign of life
        d.write(TO, &Variant::UInt32(7)).unwrap();
        d.step(Instant::now() + WAITS);
        assert!(is(&d, LOST) && !is(&d, REMOTE));
        // back alive, but only an operator gives the loops back
        d.write(COUNT, &Variant::UInt32(1)).unwrap();
        assert!(!is(&d, LOST) && !is(&d, REMOTE));
        d.write(REMOTE, &on).unwrap();
        assert!(is(&d, REMOTE));
    }

    #[test]
    fn writes_are_checked() {
        let d = Dcs::new("NVR");
        assert_eq!(d.write(FROM, &Variant::UInt32(1)), Err(StatusCode::BadNotWritable));
        assert_eq!(d.write(TO, &Variant::Double(1.0)), Err(StatusCode::BadTypeMismatch));
        assert_eq!(d.tag_of(&NodeId::new(2, "NVR.DCS.Remote")), Some(REMOTE));
        assert_eq!(d.tag_of(&NodeId::new(2, "NVR.DCS")), None);
        assert_eq!(d.tag_of(&NodeId::new(2, "NVR.A10.U11")), None);
    }
}
