//! Process simulation, ported from simulator/signals.py: sensors, PI loops, valve position tracking,
//! equipment status and gating, calculations, lab samples and sensor faults.
//!
//! Raw model values live in `values`, indexed by tag. Faults and calculations are applied on a copy,
//! `out`, which together with `quality` is what gets published.

use std::collections::HashMap;
use std::f64::consts::PI;

use rand::rngs::SmallRng;
use rand::{Rng, SeedableRng};
use rand_distr::{Distribution, Exp, StandardNormal};

use crate::calc::{self, Expr};
use crate::plant::{Kind, Plant};

pub const GOOD: u8 = 0;
pub const UNCERTAIN: u8 = 1;
pub const BAD: u8 = 2;

const NONE: u8 = 0;
const F_BAD: u8 = 1;
const F_STUCK: u8 = 2;
const F_UNCERTAIN: u8 = 3;
const F_SPIKE: u8 = 4;
const FAULT_WEIGHTS: [f64; 4] = [0.35, 0.25, 0.25, 0.15];

/// Loop process model in normalised units: u_ss = bias + GAIN * op + disturbance
const GAIN: f64 = 0.6;

struct CalcGroup {
    expr: Expr,
    slots: usize,
    out: Vec<usize>,
    /// per instance, `slots` tag indices
    vars: Vec<usize>,
}

pub struct Sim {
    pub dt: f64,
    rng: SmallRng,
    pub values: Vec<f64>,
    pub out: Vec<f64>,
    pub quality: Vec<u8>,
    pub lo: Vec<f64>,
    pub hi: Vec<f64>,
    pub span: Vec<f64>,

    s_idx: Vec<usize>,
    s_base: Vec<f64>,
    s_noise: Vec<f64>,
    s_drift: Vec<f64>,
    s_tau: Vec<f64>,
    s_daily: Vec<f64>,
    s_phase: Vec<f64>,
    s_state: Vec<f64>,

    pub l_pv: Vec<usize>,
    pub l_sp: Vec<usize>,
    pub l_op: Vec<usize>,
    l_lo: Vec<f64>,
    l_span: Vec<f64>,
    l_ubase: Vec<f64>,
    l_usp: Vec<f64>,
    l_u: Vec<f64>,
    l_noise: Vec<f64>,
    l_drift: Vec<f64>,
    l_tau: Vec<f64>,
    l_taup: Vec<f64>,
    l_steprate: Vec<f64>,
    l_dist: Vec<f64>,
    l_bias: Vec<f64>,
    l_int: Vec<f64>,

    tr_idx: Vec<usize>,
    tr_src: Vec<usize>,
    tr_tau: Vec<f64>,
    tr_noise: Vec<f64>,
    tr_offset: Vec<f64>,
    tr_state: Vec<f64>,

    st_idx: Vec<usize>,
    st_trip: Vec<f64>,
    st_down: Vec<f64>,
    st_restart: Vec<f64>,

    g_idx: Vec<usize>,
    g_status: Vec<usize>,

    calcs: Vec<CalcGroup>,

    pub lab_interval: f64,
    pub lb_idx: Vec<usize>,
    lb_follow: Vec<i64>,
    lb_base: Vec<f64>,
    lb_noise: Vec<f64>,
    lb_drift: Vec<f64>,
    lb_tau: Vec<f64>,
    lb_state: Vec<f64>,
    lb_due: Vec<f64>,
    lb_sample_time: Vec<f64>,
    lb_pos: HashMap<usize, usize>,

    f_idx: Vec<usize>,
    f_type: Vec<u8>,
    f_end: Vec<f64>,
    f_value: Vec<f64>,
    f_duration: f64,
    pub f_rate: f64,
    pub fault_starts: u64,
}

pub struct Options {
    pub dt: f64,
    pub lab_interval: f64,
    pub fault_share: f64,
    pub fault_duration: f64,
    pub seed: u64,
    pub now: f64,
}

impl Sim {
    pub fn new(plant: &Plant, o: &Options) -> Result<Sim, String> {
        let n = plant.tags.len();
        let lo: Vec<f64> = (0..n).map(|i| plant.lo(i)).collect();
        let hi: Vec<f64> = (0..n).map(|i| plant.hi(i)).collect();
        let span: Vec<f64> = (0..n).map(|i| (hi[i] - lo[i]).max(1e-9)).collect();
        let values: Vec<f64> = plant.tags.iter().map(|t| t.base).collect();
        let mut s = Sim {
            dt: o.dt,
            rng: SmallRng::seed_from_u64(o.seed),
            out: values.clone(),
            values,
            quality: vec![GOOD; n],
            lo,
            hi,
            span,
            s_idx: vec![], s_base: vec![], s_noise: vec![], s_drift: vec![], s_tau: vec![], s_daily: vec![],
            s_phase: vec![], s_state: vec![],
            l_pv: vec![], l_sp: vec![], l_op: vec![], l_lo: vec![], l_span: vec![], l_ubase: vec![], l_usp: vec![],
            l_u: vec![], l_noise: vec![], l_drift: vec![], l_tau: vec![], l_taup: vec![], l_steprate: vec![],
            l_dist: vec![], l_bias: vec![], l_int: vec![],
            tr_idx: vec![], tr_src: vec![], tr_tau: vec![], tr_noise: vec![], tr_offset: vec![], tr_state: vec![],
            st_idx: vec![], st_trip: vec![], st_down: vec![], st_restart: vec![],
            g_idx: vec![], g_status: vec![],
            calcs: vec![],
            lab_interval: o.lab_interval,
            lb_idx: vec![], lb_follow: vec![], lb_base: vec![], lb_noise: vec![], lb_drift: vec![], lb_tau: vec![],
            lb_state: vec![], lb_due: vec![], lb_sample_time: vec![], lb_pos: HashMap::new(),
            f_idx: vec![], f_type: vec![], f_end: vec![], f_value: vec![], f_duration: o.fault_duration,
            f_rate: 0.0, fault_starts: 0,
        };
        s.init_sensors(plant);
        s.init_loops(plant);
        s.init_tracking(plant)?;
        s.init_status(plant);
        s.init_gates(plant)?;
        s.init_calcs(plant)?;
        s.init_labs(plant, o.now);
        s.init_faults(plant, o.fault_share, o.now);
        s.out.clone_from(&s.values);
        s.calc();
        Ok(s)
    }

    fn normal(&mut self) -> f64 {
        self.rng.sample(StandardNormal)
    }

    fn sign(&mut self) -> f64 {
        if self.rng.random::<bool>() { 1.0 } else { -1.0 }
    }

    // ---------------------------------------------------------------- sensors
    fn init_sensors(&mut self, plant: &Plant) {
        let loop_pv: std::collections::HashSet<usize> = plant.loops.iter().map(|l| l[0] as usize).collect();
        for (i, t) in plant.tags.iter().enumerate() {
            let p = plant.p(i);
            if t.kind != Kind::Pv || loop_pv.contains(&i) || p.s("tracks").is_some() {
                continue;
            }
            let span = self.span[i];
            self.s_idx.push(i);
            self.s_base.push(self.values[i]);
            self.s_noise.push(p.f("noise", 0.0) * span);
            let drift = p.f("drift", 0.0) * span;
            self.s_drift.push(drift);
            self.s_tau.push(p.f("tau", 900.0).max(self.dt));
            self.s_daily.push(p.f("daily", 0.0) * span);
            let phase = self.rng.random_range(0.0..2.0 * PI);
            self.s_phase.push(phase);
            let z = self.normal();
            self.s_state.push(z * drift);
        }
    }

    fn step_sensors(&mut self, t_wall: f64) {
        let day = 2.0 * PI * (t_wall % 86400.0) / 86400.0;
        for k in 0..self.s_idx.len() {
            let a = self.dt / self.s_tau[k];
            let z = self.normal();
            self.s_state[k] += -self.s_state[k] * a + self.s_drift[k] * (2.0 * a).sqrt() * z;
            let z = self.normal();
            let i = self.s_idx[k];
            let v = self.s_base[k] + self.s_state[k] + self.s_daily[k] * (day + self.s_phase[k]).sin()
                + self.s_noise[k] * z;
            self.values[i] = v.clamp(self.lo[i], self.hi[i]);
        }
    }

    // ---------------------------------------------------------------- PI loops
    fn init_loops(&mut self, plant: &Plant) {
        for l in &plant.loops {
            let (pv, sp, op) = (l[0] as usize, l[1] as usize, l[2] as usize);
            let p = plant.p(pv);
            let (lo, span) = (self.lo[pv], self.span[pv]);
            let ubase = (self.values[pv] - lo) / span;
            let taup = p.f("tau_p", 60.0).max(2.0 * self.dt);
            let bias = ubase - GAIN * 0.5;
            let kc = 2.0 / GAIN;
            let opv = ((ubase - bias) / GAIN).clamp(0.0, 1.0);
            self.l_pv.push(pv);
            self.l_sp.push(sp);
            self.l_op.push(op);
            self.l_lo.push(lo);
            self.l_span.push(span);
            self.l_ubase.push(ubase);
            self.l_usp.push(ubase);
            self.l_u.push(ubase);
            self.l_noise.push(p.f("noise", 0.0));
            self.l_drift.push(p.f("drift", 0.0));
            self.l_tau.push(p.f("tau", 600.0).max(self.dt));
            self.l_taup.push(taup);
            self.l_steprate.push(p.f("sp_step_rate", 0.5) / 3600.0);
            self.l_dist.push(0.0);
            self.l_bias.push(bias);
            self.l_int.push(opv * taup / kc);
            self.values[op] = opv * 100.0;
        }
    }

    /// A setpoint written by an OPC UA client (`pos` indexes the loop arrays).
    pub fn set_external_sp(&mut self, pos: usize, value: f64) {
        self.l_usp[pos] = ((value - self.l_lo[pos]) / self.l_span[pos]).clamp(0.0, 1.0);
    }

    fn step_loops(&mut self) {
        let dt = self.dt;
        let kc = 2.0 / GAIN;
        for k in 0..self.l_pv.len() {
            // operator setpoint changes
            if self.rng.random::<f64>() < self.l_steprate[k] * dt {
                let delta = self.sign() * self.rng.random_range(0.02..0.08);
                let lo = (self.l_ubase[k] - 0.15).max(0.05);
                let hi = (self.l_ubase[k] + 0.15).min(0.95);
                self.l_usp[k] = (self.l_usp[k] + delta).clamp(lo, hi);
            }
            // unmeasured disturbance
            let a = dt / self.l_tau[k];
            let z = self.normal();
            self.l_dist[k] += -self.l_dist[k] * a + self.l_drift[k] * (2.0 * a).sqrt() * z;
            let z = self.normal();
            let meas = self.l_u[k] + self.l_noise[k] * z;
            let e = self.l_usp[k] - meas;
            self.l_int[k] += e * dt;
            let ti = self.l_taup[k];
            let raw = kc * (e + self.l_int[k] / ti);
            let op = raw.clamp(0.0, 1.0);
            if raw != op {
                self.l_int[k] -= e * dt; // anti-windup: stop integrating while saturated
            }
            self.l_u[k] += (dt / self.l_taup[k]).min(0.5) * (self.l_bias[k] + GAIN * op + self.l_dist[k] - self.l_u[k]);
            self.values[self.l_pv[k]] = self.l_lo[k] + self.l_span[k] * meas.clamp(0.0, 1.0);
            self.values[self.l_sp[k]] = self.l_lo[k] + self.l_span[k] * self.l_usp[k];
            self.values[self.l_op[k]] = op * 100.0;
        }
    }

    // ---------------------------------------------------------------- valve position feedback
    fn init_tracking(&mut self, plant: &Plant) -> Result<(), String> {
        for (i, t) in plant.tags.iter().enumerate() {
            let p = plant.p(i);
            let Some(tr) = p.s("tracks") else { continue };
            if t.kind != Kind::Pv {
                continue;
            }
            let eq = &plant.equipment[t.equipment as usize];
            let src = *eq.keys.get(&format!("{tr}_op")).ok_or_else(|| format!("{}: no loop {tr}", t.name))? as usize;
            let span = self.span[i];
            let offset = self.normal() * 0.005 * span;
            self.tr_idx.push(i);
            self.tr_src.push(src);
            self.tr_tau.push(p.f("stroke", 4.0).max(1e-3));
            self.tr_noise.push(p.f("noise", 0.0) * span);
            self.tr_offset.push(offset);
            self.tr_state.push(self.values[src] + offset);
            self.values[i] = self.values[src] + offset;
        }
        Ok(())
    }

    fn step_tracking(&mut self) {
        for k in 0..self.tr_idx.len() {
            let a = (self.dt / self.tr_tau[k]).min(1.0);
            self.tr_state[k] += a * (self.values[self.tr_src[k]] + self.tr_offset[k] - self.tr_state[k]);
            let z = self.normal();
            let i = self.tr_idx[k];
            self.values[i] = (self.tr_state[k] + self.tr_noise[k] * z).clamp(self.lo[i], self.hi[i]);
        }
    }

    // ---------------------------------------------------------------- status and gating
    fn init_status(&mut self, plant: &Plant) {
        for (i, t) in plant.tags.iter().enumerate() {
            if t.kind == Kind::Status {
                let p = plant.p(i);
                self.st_idx.push(i);
                self.st_trip.push(p.f("trip_rate", 0.02) / 3600.0);
                self.st_down.push(p.f("down_time", 900.0));
                self.st_restart.push(0.0);
            }
        }
    }

    fn step_status(&mut self, t: f64) {
        for k in 0..self.st_idx.len() {
            let i = self.st_idx[k];
            let running = self.values[i] > 0.5;
            if running && self.rng.random::<f64>() < self.st_trip[k] * self.dt {
                let down = Exp::new(1.0 / self.st_down[k].max(1e-9)).unwrap().sample(&mut self.rng);
                self.st_restart[k] = t + down;
                self.values[i] = 0.0;
            } else if !running && t >= self.st_restart[k] {
                self.values[i] = 1.0;
            }
        }
    }

    fn init_gates(&mut self, plant: &Plant) -> Result<(), String> {
        for (i, t) in plant.tags.iter().enumerate() {
            if t.kind != Kind::Pv {
                continue;
            }
            if let Some(key) = plant.p(i).s("gate") {
                let eq = &plant.equipment[t.equipment as usize];
                let s = *eq.keys.get(key).ok_or_else(|| format!("{}: no gate {key}", t.name))?;
                self.g_idx.push(i);
                self.g_status.push(s as usize);
            }
        }
        Ok(())
    }

    fn apply_gates(&mut self) {
        for k in 0..self.g_idx.len() {
            if self.values[self.g_status[k]] < 0.5 {
                let g = self.g_idx[k];
                self.values[g] = 0.0f64.clamp(self.lo[g], self.hi[g]);
            }
        }
    }

    // ---------------------------------------------------------------- calculations
    fn init_calcs(&mut self, plant: &Plant) -> Result<(), String> {
        // one group per (template, key), so each expression is parsed once
        let mut groups: Vec<(String, String, CalcGroup, Vec<String>)> = Vec::new();
        for (i, t) in plant.tags.iter().enumerate() {
            if t.kind != Kind::Cv {
                continue;
            }
            let p = plant.p(i);
            let eq = &plant.equipment[t.equipment as usize];
            let key = p.s("key").unwrap_or("").to_owned();
            let g = match groups.iter().position(|g| g.0 == eq.template && g.1 == key) {
                Some(g) => g,
                None => {
                    let src = p.s("expr").ok_or_else(|| format!("{}: cv without expr", t.name))?;
                    let c = calc::compile(src).map_err(|e| format!("{}: {e}", t.name))?;
                    groups.push((eq.template.clone(), key,
                                 CalcGroup { expr: c.expr, slots: c.names.len(), out: vec![], vars: vec![] }, c.names));
                    groups.len() - 1
                }
            };
            let (_, _, grp, names) = &mut groups[g];
            grp.out.push(i);
            for n in names.iter() {
                let v = *eq.keys.get(n).ok_or_else(|| format!("{}: unknown name {n} in expr", t.name))?;
                grp.vars.push(v as usize);
            }
        }
        self.calcs = groups.into_iter().map(|g| g.2).collect();
        Ok(())
    }

    pub fn calc(&mut self) {
        let mut buf = Vec::new();
        for g in &self.calcs {
            for (k, &o) in g.out.iter().enumerate() {
                buf.clear();
                buf.extend(g.vars[k * g.slots..(k + 1) * g.slots].iter().map(|&i| self.out[i]));
                let v = calc::eval(&g.expr, &buf);
                let v = if v.is_nan() { 0.0 } else if v == f64::INFINITY { self.hi[o] } else if v == f64::NEG_INFINITY {
                    self.lo[o]
                } else {
                    v
                };
                self.out[o] = v.clamp(self.lo[o], self.hi[o]);
            }
        }
    }

    // ---------------------------------------------------------------- lab values
    fn init_labs(&mut self, plant: &Plant, now: f64) {
        for (i, t) in plant.tags.iter().enumerate() {
            if t.kind != Kind::Lv {
                continue;
            }
            let p = plant.p(i);
            // lab noise and drift are relative to the value (analysis repeatability), not the range
            let scale = self.values[i].abs().max(1e-6);
            let follow = p.s("follows").and_then(|f| plant.equipment[t.equipment as usize].keys.get(f))
                .map(|&x| x as i64).unwrap_or(-1);
            let drift = p.f("drift", 0.0) * scale;
            self.lb_pos.insert(i, self.lb_idx.len());
            self.lb_idx.push(i);
            self.lb_follow.push(follow);
            self.lb_base.push(self.values[i]);
            self.lb_noise.push(p.f("noise", 0.0) * scale);
            self.lb_drift.push(drift);
            self.lb_tau.push(p.f("tau", 21600.0).max(1.0));
            let z = self.normal();
            self.lb_state.push(z * drift);
            // samples are staggered over the interval; first results arrive within one interval
            let due = now + self.rng.random_range(0.0..self.lab_interval.max(1e-9));
            self.lb_due.push(due);
            self.lb_sample_time.push(now);
        }
        let all: Vec<usize> = (0..self.lb_idx.len()).collect();
        self.lab_sample(&all, now);
    }

    fn lab_sample(&mut self, ks: &[usize], now: f64) -> Vec<usize> {
        let mut out = Vec::with_capacity(ks.len());
        for &k in ks {
            let a = (self.lab_interval / self.lb_tau[k]).min(1.0);
            let z = self.normal();
            self.lb_state[k] += -self.lb_state[k] * a + self.lb_drift[k] * (2.0 * a).sqrt() * z;
            let f = self.lb_follow[k];
            let reference = if f >= 0 { self.values[f as usize] } else { self.lb_base[k] + self.lb_state[k] };
            let z = self.normal();
            let i = self.lb_idx[k];
            self.values[i] = (reference + self.lb_noise[k] * z).clamp(self.lo[i], self.hi[i]);
            // result is reported 15-45 min (max 3/4 interval) after the sample was taken
            let delay = self.rng.random_range(0.25..0.75) * self.lab_interval.min(3600.0);
            self.lb_sample_time[k] = now - delay;
            out.push(i);
        }
        out
    }

    fn step_labs(&mut self, now: f64) -> Vec<usize> {
        let mut due = Vec::new();
        for k in 0..self.lb_idx.len() {
            if now >= self.lb_due[k] {
                self.lb_due[k] += self.lab_interval * ((now - self.lb_due[k] + 1e-9) / self.lab_interval).ceil();
                due.push(k);
            }
        }
        if due.is_empty() { due } else { self.lab_sample(&due, now) }
    }

    /// Sample time (epoch seconds) of a lab tag's current value.
    pub fn lab_source_time(&self, tag: usize) -> f64 {
        self.lb_sample_time[self.lb_pos[&tag]]
    }

    // ---------------------------------------------------------------- faults
    fn init_faults(&mut self, plant: &Plant, share: f64, now: f64) {
        for (i, t) in plant.tags.iter().enumerate() {
            if matches!(t.kind, Kind::Pv | Kind::Lv) {
                self.f_idx.push(i);
            }
        }
        let n = self.f_idx.len();
        self.f_type = vec![NONE; n];
        self.f_end = vec![0.0; n];
        self.f_value = vec![0.0; n];
        let share = share.clamp(0.0, 0.5);
        self.f_rate = if share > 0.0 { share / (self.f_duration * (1.0 - share)) } else { 0.0 };
        // start at the steady state share instead of building up over the first fault durations
        let start: Vec<usize> = (0..n).filter(|_| self.rng.random::<f64>() < share).collect();
        self.start_faults(&start, now);
    }

    fn start_faults(&mut self, ks: &[usize], t: f64) {
        self.fault_starts += ks.len() as u64;
        let exp = Exp::new(1.0 / self.f_duration.max(1e-9)).unwrap();
        for &k in ks {
            let r = self.rng.random::<f64>();
            let mut acc = 0.0;
            let mut ty = F_SPIKE;
            for (j, w) in FAULT_WEIGHTS.iter().enumerate() {
                acc += w;
                if r < acc {
                    ty = [F_BAD, F_STUCK, F_UNCERTAIN, F_SPIKE][j];
                    break;
                }
            }
            self.f_type[k] = ty;
            self.f_end[k] = t + if ty == F_SPIKE { self.dt * 0.5 } else { exp.sample(&mut self.rng) };
            self.f_value[k] = self.values[self.f_idx[k]];
        }
    }

    fn step_faults(&mut self, t: f64) {
        let n = self.f_idx.len();
        let mut start = Vec::new();
        for k in 0..n {
            if self.f_type[k] != NONE && t >= self.f_end[k] {
                self.f_type[k] = NONE;
            }
            if self.f_rate > 0.0 && self.f_type[k] == NONE && self.rng.random::<f64>() < self.f_rate * self.dt {
                start.push(k);
            }
        }
        self.start_faults(&start, t);
        for k in 0..n {
            let i = self.f_idx[k];
            let (q, v) = match self.f_type[k] {
                F_BAD => (BAD, self.f_value[k]),
                F_STUCK => (GOOD, self.f_value[k]),
                F_UNCERTAIN => {
                    let z = self.normal();
                    (UNCERTAIN, (self.out[i] + 0.03 * self.span[i] * z).clamp(self.lo[i], self.hi[i]))
                }
                F_SPIKE => {
                    let s = self.sign();
                    (GOOD, (self.out[i] + s * 0.3 * self.span[i]).clamp(self.lo[i], self.hi[i]))
                }
                _ => (GOOD, self.out[i]),
            };
            self.out[i] = v;
            self.quality[i] = q;
        }
    }

    pub fn fault_counts(&self) -> [usize; 4] {
        let mut c = [0; 4];
        for &f in &self.f_type {
            if f != NONE {
                c[(f - 1) as usize] += 1;
            }
        }
        c
    }

    // ---------------------------------------------------------------- tick
    /// Advance one tick. Returns the indices of lab tags that got a new sample.
    pub fn step(&mut self, t: f64) -> Vec<usize> {
        self.step_status(t);
        self.step_sensors(t);
        self.step_loops();
        self.step_tracking();
        self.apply_gates();
        let lab = self.step_labs(t);
        // faults hit the published signal before calculations, so CVs inherit stuck or spiking inputs
        self.out.copy_from_slice(&self.values);
        self.step_faults(t);
        self.calc();
        lab
    }
}
