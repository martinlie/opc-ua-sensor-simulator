//! The plant model exported by tools/export_plant.py (same tags, bases and parameters as simulator/plant.py).

use std::collections::HashMap;
use std::path::Path;

use serde::Deserialize;
use serde_json::Value;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Pv,
    Sp,
    Op,
    Cv,
    Lv,
    Status,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Rate {
    Fast,
    Slow,
    Lab,
}

/// Merged template tag definition (simulator/plant.yaml defaults + template).
#[derive(Debug, Default)]
pub struct Params {
    pub raw: serde_json::Map<String, Value>,
    pub desc: String,
    pub eu: String,
    pub lo: f64,
    pub hi: f64,
}

impl Params {
    pub fn f(&self, name: &str, default: f64) -> f64 {
        self.raw.get(name).and_then(Value::as_f64).unwrap_or(default)
    }
    pub fn s(&self, name: &str) -> Option<&str> {
        self.raw.get(name).and_then(Value::as_str)
    }
}

pub struct Tag {
    pub name: String,
    pub path: String,
    pub kind: Kind,
    pub boolean: bool,
    pub base: f64,
    pub rate: Rate,
    pub params: u32,
    pub equipment: u32,
}

pub struct Equipment {
    pub id: String,
    pub name: String,
    pub path: String,
    pub template: String,
    pub unit: u32,
    pub keys: HashMap<String, u32>,
    pub tags: std::ops::Range<u32>,
}

pub struct Unit {
    pub id: String,
    pub name: String,
    pub path: String,
    pub area: u32,
    pub equipment: std::ops::Range<u32>,
}

pub struct Area {
    pub id: String,
    pub name: String,
    pub path: String,
    pub units: std::ops::Range<u32>,
}

pub struct Plant {
    pub id: String,
    pub name: String,
    pub namespace: String,
    pub params: Vec<Params>,
    pub areas: Vec<Area>,
    pub units: Vec<Unit>,
    pub equipment: Vec<Equipment>,
    pub tags: Vec<Tag>,
    /// (pv, sp, op) tag indices
    pub loops: Vec<[u32; 3]>,
}

impl Plant {
    pub fn p(&self, tag: usize) -> &Params {
        &self.params[self.tags[tag].params as usize]
    }
    pub fn lo(&self, tag: usize) -> f64 {
        self.p(tag).lo
    }
    pub fn hi(&self, tag: usize) -> f64 {
        self.p(tag).hi
    }
}

#[derive(Deserialize)]
struct FPlant {
    version: u32,
    plant: FHeader,
    params: Vec<serde_json::Map<String, Value>>,
    areas: Vec<FArea>,
    loops: Vec<[u32; 3]>,
}
#[derive(Deserialize)]
struct FHeader {
    id: String,
    name: String,
    namespace: String,
}
#[derive(Deserialize)]
struct FArea {
    id: String,
    name: String,
    units: Vec<FUnit>,
}
#[derive(Deserialize)]
struct FUnit {
    id: String,
    name: String,
    equipment: Vec<FEq>,
}
#[derive(Deserialize)]
struct FEq {
    id: String,
    name: String,
    template: String,
    keys: HashMap<String, u32>,
    /// [name, kind, vtype, base, rate, params]
    tags: Vec<(String, String, String, f64, String, u32)>,
}

pub fn load(path: &Path) -> Result<Plant, String> {
    let text = std::fs::read_to_string(path).map_err(|e| format!("{}: {e}", path.display()))?;
    let f: FPlant = serde_json::from_str(&text).map_err(|e| format!("{}: {e}", path.display()))?;
    if f.version != 1 {
        return Err(format!("{}: unsupported version {}", path.display(), f.version));
    }
    let params = f
        .params
        .into_iter()
        .map(|raw| {
            let (lo, hi) = match raw.get("range").and_then(Value::as_array) {
                Some(r) if r.len() == 2 => (r[0].as_f64().unwrap_or(0.0), r[1].as_f64().unwrap_or(1.0)),
                _ => (0.0, 1.0),
            };
            Params {
                desc: raw.get("desc").and_then(Value::as_str).unwrap_or("").to_owned(),
                eu: raw.get("eu").and_then(Value::as_str).unwrap_or("").to_owned(),
                lo,
                hi,
                raw,
            }
        })
        .collect();
    let mut p = Plant {
        id: f.plant.id.clone(),
        name: f.plant.name,
        namespace: f.plant.namespace,
        params,
        areas: Vec::new(),
        units: Vec::new(),
        equipment: Vec::new(),
        tags: Vec::new(),
        loops: f.loops,
    };
    for a in f.areas {
        let apath = format!("{}.{}", f.plant.id, a.id);
        let u0 = p.units.len() as u32;
        for u in a.units {
            let upath = format!("{apath}.{}", u.id);
            let e0 = p.equipment.len() as u32;
            for e in u.equipment {
                let epath = format!("{upath}.{}", e.id);
                let t0 = p.tags.len() as u32;
                let eq_idx = p.equipment.len() as u32;
                for (name, kind, vtype, base, rate, params) in e.tags {
                    let kind = match kind.as_str() {
                        "pv" => Kind::Pv,
                        "sp" => Kind::Sp,
                        "op" => Kind::Op,
                        "cv" => Kind::Cv,
                        "lv" => Kind::Lv,
                        "status" => Kind::Status,
                        k => return Err(format!("{name}: unknown kind {k}")),
                    };
                    let rate = match rate.as_str() {
                        "fast" => Rate::Fast,
                        "slow" => Rate::Slow,
                        "lab" => Rate::Lab,
                        r => return Err(format!("{name}: unknown rate {r}")),
                    };
                    p.tags.push(Tag {
                        path: format!("{epath}.{name}"),
                        name,
                        kind,
                        boolean: vtype == "Boolean",
                        base,
                        rate,
                        params,
                        equipment: eq_idx,
                    });
                }
                p.equipment.push(Equipment {
                    id: e.id,
                    name: e.name,
                    path: epath,
                    template: e.template,
                    unit: p.units.len() as u32,
                    keys: e.keys,
                    tags: t0..p.tags.len() as u32,
                });
            }
            p.units.push(Unit {
                id: u.id,
                name: u.name,
                path: upath,
                area: p.areas.len() as u32,
                equipment: e0..p.equipment.len() as u32,
            });
        }
        p.areas.push(Area { id: a.id, name: a.name, path: apath, units: u0..p.units.len() as u32 });
    }
    Ok(p)
}
