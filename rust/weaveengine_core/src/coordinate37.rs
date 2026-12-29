//! Short-horizon coordination for the existing topological search. All reservations
//! are advice. The live topology remains the authority on insertion and DRC.
use numpy::PyReadonlyArray1;
use pyo3::{exceptions::PyValueError, prelude::*};
use std::collections::{BTreeMap, BTreeSet};
use std::time::{Duration, Instant};

const BASE: usize = 6;
const EXPANDED: usize = 12;
const ALTERNATIVES: usize = 5;
const MAX_NODES: usize = 20_000;
const EPS: f64 = 1e-9;

type Endpoint = (i64, String, f64, f64, f64, f64);
type Input = (
    usize,
    i64,
    f64,
    Endpoint,
    Endpoint,
    Vec<(f64, Vec<usize>)>,
    Option<usize>,
);
type Pair = (usize, usize, usize, usize, f64);
type CandidateId = (usize, usize);
type Costs = BTreeMap<(CandidateId, CandidateId), f64>;
type State<'a> = (PyReadonlyArray1<'a, f64>, PyReadonlyArray1<'a, f64>);
type Reply = (Vec<(usize, Option<usize>)>, BTreeMap<String, usize>);

fn ordered_pair(a: CandidateId, b: CandidateId) -> (CandidateId, CandidateId) {
    if a < b {
        (a, b)
    } else {
        (b, a)
    }
}

#[derive(Clone, Copy)]
struct End {
    owner: usize,
    pad: i64,
    side: u8,
    position: f64,
    target: f64,
}
impl End {
    fn new(owner: usize, p: &Endpoint, q: &Endpoint) -> Self {
        let (mut dx, mut dy) = (p.2 - p.4, p.3 - p.5);
        if dx.abs() + dy.abs() <= EPS {
            (dx, dy) = (q.2 - p.2, q.3 - p.3);
        }
        let vertical_side = dx.abs() >= dy.abs();
        let (side, position, target) = if vertical_side {
            (if dx < 0. { 0 } else { 1 }, p.3, q.3)
        } else {
            (if dy < 0. { 2 } else { 3 }, p.2, q.2)
        };
        Self {
            owner,
            pad: p.0,
            side,
            position,
            target,
        }
    }

    fn inverted(&self, rhs: Self) -> bool {
        self.owner == rhs.owner
            && self.side == rhs.side
            && (self.position - rhs.position) * (self.target - rhs.target) < -EPS
    }
}

struct Route {
    // Keep the original index for Python and the pairwise crossing table.
    index: usize,
    cost: f64,
    layer: Option<usize>,
    slots: Vec<usize>,
}
struct Wire {
    id: usize,
    net: i64,
    weight: f64,
    ends: [End; 2],
    routes: Vec<Route>,
    // For each (net, gate), the alternatives using it, as a small bit mask.
    coverage: Vec<(usize, u8)>,
}
#[derive(Default)]
struct Component {
    members: Vec<(usize, End)>,
    density: f64,
}

// A slot represents one prospective trunk. Like adjacent wires on a gate,
// branches of the same known net reserve their maximum width, not the sum.
// Actual placement can split the trunk. Always re-read state.load afterwards.
#[derive(Default)]
struct Slot {
    gate: usize,
    expected: f64,
    mandatory: f64,
    placed: f64,
}
#[derive(Default)]
struct Gate {
    key: usize,
    cap: f64,
    held: f64,
    // Both include held. Reserved is a lower estimate for sampled unique exits.
    expected: f64,
    reserved: f64,
    users: Vec<usize>,
    hot: bool,
    protected: bool,
}
impl Gate {
    fn fraction(&self) -> f64 {
        if self.cap <= 0. {
            return if self.expected > EPS { 1. } else { 0. };
        }
        self.expected / self.cap
    }
    fn pressure(&mut self) {
        let fill = self.fraction();
        self.hot = fill >= 0.85 || (self.hot && fill >= 0.70);
        self.protected = self.reserved > self.held + EPS;
    }
}

#[derive(Default, Clone, Copy)]
struct Risk {
    scarcity: f64,
    pressure: f64,
}
impl Risk {
    fn urgency(self) -> f64 {
        0.20 * self.scarcity + 0.15 * self.pressure
    }
}

#[pyclass]
pub struct Coordinator37 {
    width: usize,
    pitch: f64,
    lambda_conf: f64,
    ids: BTreeMap<usize, usize>,
    wires: Vec<Wire>,
    components: Vec<Component>,
    costs: Costs,
    gates: Vec<Gate>,
    slots: Vec<Slot>,
}

#[pymethods]
impl Coordinator37 {
    #[new]
    fn new(
        mut wires: Vec<Input>,
        conflicts: Vec<Pair>,
        width: usize,
        pitch: f64,
        lambda_conf: f64,
    ) -> PyResult<Self> {
        if width == 0
            || !pitch.is_finite()
            || pitch <= 0.
            || !lambda_conf.is_finite()
            || lambda_conf < 0.
        {
            return Err(PyValueError::new_err(
                "invalid layer stride, pitch or crossing price",
            ));
        }
        wires.sort_by_key(|w| w.0);
        let mut out = Self {
            width,
            pitch,
            lambda_conf,
            ids: BTreeMap::new(),
            wires: vec![],
            components: vec![],
            costs: BTreeMap::new(),
            gates: vec![],
            slots: vec![],
        };
        let mut owners = BTreeMap::new();
        let mut points: Vec<BTreeMap<i64, (f64, f64)>> = vec![];
        let mut gate_index = BTreeMap::new();
        let mut slot_index = BTreeMap::new();
        for (id, net, weight, src, dst, paths, chosen) in wires {
            let w = out.wires.len();
            if out.ids.insert(id, w).is_some() || !weight.is_finite() || weight <= 0. {
                return Err(PyValueError::new_err(
                    "duplicate wire ID or invalid wire weight",
                ));
            }
            let mut endpoint = |p: &Endpoint, q: &Endpoint| -> PyResult<End> {
                if ![p.2, p.3, p.4, p.5].iter().all(|v| v.is_finite()) {
                    return Err(PyValueError::new_err("non-finite terminal position"));
                }
                // Do not turn every unowned pad into a single giant footprint.
                let key = (p.1.clone(), p.1.is_empty().then_some(p.0));
                let owner = *owners.entry(key).or_insert_with(|| {
                    points.push(BTreeMap::new());
                    out.components.push(Component::default());
                    out.components.len() - 1
                });
                let end = End::new(owner, p, q);
                points[owner].insert(p.0, (p.2, p.3));
                out.components[owner].members.push((w, end));
                Ok(end)
            };
            let ends = [endpoint(&src, &dst)?, endpoint(&dst, &src)?];
            let mut paths: Vec<_> = paths
                .into_iter()
                .enumerate()
                .filter(|(_, p)| p.0.is_finite())
                .collect();
            paths.sort_by(|(i, a), (j, b)| {
                (Some(*i) != chosen)
                    .cmp(&(Some(*j) != chosen))
                    .then_with(|| a.0.total_cmp(&b.0))
                    .then(i.cmp(j))
            });
            let mut routes = vec![];
            let mut coverage = BTreeMap::<usize, u8>::new();
            let mut seen = BTreeSet::new();
            for (index, (cost, mut keys)) in paths {
                keys.sort_unstable();
                keys.dedup();
                if !seen.insert(keys.clone()) {
                    continue;
                }
                let layer = keys.first().map(|k| k / width);
                let mut slots = vec![];
                for key in keys {
                    let g = *gate_index.entry(key).or_insert_with(|| {
                        out.gates.push(Gate {
                            key,
                            ..Gate::default()
                        });
                        out.gates.len() - 1
                    });
                    let trunk = (g, net, (net < 0).then_some(w));
                    let s = *slot_index.entry(trunk).or_insert_with(|| {
                        out.slots.push(Slot {
                            gate: g,
                            ..Slot::default()
                        });
                        out.slots.len() - 1
                    });
                    *coverage.entry(s).or_default() |= 1 << routes.len();
                    slots.push(s);
                }
                routes.push(Route {
                    index,
                    cost,
                    layer,
                    slots,
                });
                if routes.len() == ALTERNATIVES {
                    break;
                }
            }
            for s in coverage.keys() {
                out.gates[out.slots[*s].gate].users.push(w);
            }
            out.wires.push(Wire {
                id,
                net,
                weight,
                ends,
                routes,
                coverage: coverage.into_iter().collect(),
            });
        }
        for (part, pads) in out.components.iter_mut().zip(points) {
            // Pad density along the outline accommodates both long headers and QFPs.
            let mut bounds = (
                f64::INFINITY,
                f64::NEG_INFINITY,
                f64::INFINITY,
                f64::NEG_INFINITY,
            );
            for &(x, y) in pads.values() {
                bounds = (
                    bounds.0.min(x),
                    bounds.1.max(x),
                    bounds.2.min(y),
                    bounds.3.max(y),
                );
            }
            let span = 2. * ((bounds.1 - bounds.0) + (bounds.3 - bounds.2));
            let occupied = pitch * pads.len().saturating_sub(1) as f64;
            part.density = occupied / (span.max(pitch) + occupied);
        }
        for (a, i, b, j, value) in conflicts {
            if !value.is_finite() || value < 0. {
                return Err(PyValueError::new_err("invalid candidate pair penalty"));
            }
            if a != b && value > 0. {
                let key = ordered_pair((a, i), (b, j));
                out.costs
                    .entry(key)
                    .and_modify(|v| *v = v.max(value))
                    .or_insert(value);
            }
        }
        Ok(out)
    }

    #[pyo3(signature = (pending, states, budget_ms=100, *, by_work=false))]
    fn next_group(
        &mut self,
        pending: Vec<usize>,
        states: Vec<State<'_>>,
        budget_ms: u64,
        by_work: bool,
    ) -> PyResult<Reply> {
        let live = states
            .iter()
            .map(|(cap, load)| Ok((cap.as_slice()?, load.as_slice()?)))
            .collect::<PyResult<Vec<_>>>()?;
        // Work mode is bounded by the tree size. Zero retains its meaning for old callers.
        self.plan(&pending, &live, if by_work { u64::MAX } else { budget_ms })
            .map_err(PyValueError::new_err)
    }
}

impl Coordinator37 {
    // Read only resources in the retained candidate set. Rebuilding the sparse
    // forecast also makes re-insertion after an unsuccessful attempt reversible.
    fn refresh(&mut self, live: &[(&[f64], &[f64])], pending: &[bool]) -> Result<(), &'static str> {
        for gate in &mut self.gates {
            if !gate.users.iter().any(|&w| pending[w]) {
                gate.hot = false;
                gate.protected = false;
                continue;
            }
            let (l, g) = (gate.key / self.width, gate.key % self.width);
            let &(cap, load) = live.get(l).ok_or("candidate references missing layer")?;
            gate.cap = *cap
                .get(g)
                .ok_or("candidate references missing gate capacity")?;
            gate.held = *load
                .get(g)
                .ok_or("candidate references missing gate load")?;
            if gate.cap.is_nan() || !gate.held.is_finite() {
                return Err("invalid capacity or load");
            }
            // Temporary reservations can make capacity negative. This is not a
            // reason to remove the option from the underlying search.
            gate.cap = gate.cap.max(0.);
        }
        Ok(())
    }

    // Recompute after taking out the entire active group. Its proposed load
    // will be added one selection at a time during the bounded search.
    fn forecast(&mut self, pending: &[bool], risk: &mut [Risk]) {
        for gate in &mut self.gates {
            gate.expected = gate.held;
            gate.reserved = gate.held;
        }
        for slot in &mut self.slots {
            slot.expected = 0.;
            slot.mandatory = 0.;
        }
        for (w, wire) in self.wires.iter().enumerate() {
            if !pending[w] {
                continue;
            }
            if wire.routes.is_empty() {
                risk[w].scarcity = 1.;
                continue;
            }
            let mut min = f64::INFINITY;
            let mut viable = 0u8;
            for (i, path) in wire.routes.iter().enumerate() {
                if path.slots.iter().all(|&s| {
                    let gate = &self.gates[self.slots[s].gate];
                    gate.held + wire.weight <= gate.cap + EPS
                }) {
                    viable |= 1 << i;
                    min = min.min(path.cost);
                }
            }
            risk[w].scarcity = 1. / (viable.count_ones().max(1) as f64);
            if viable == 0 {
                // Negotiation permits temporary overflow. A sampled miss does
                // not imply that a connection or a whole layer is impossible.
                viable = (1 << wire.routes.len()) - 1;
                min = wire
                    .routes
                    .iter()
                    .map(|r| r.cost)
                    .fold(f64::INFINITY, f64::min);
            }
            let mut shares = [0.; ALTERNATIVES];
            for (i, path) in wire.routes.iter().enumerate() {
                if viable & (1 << i) != 0 {
                    shares[i] = (-(path.cost - min) / min.abs().max(self.pitch)).exp();
                }
            }
            let scale = wire.weight / shares.iter().sum::<f64>();
            for &(s, mask) in &wire.coverage {
                let slot = &mut self.slots[s];
                if mask & viable == viable {
                    slot.mandatory = slot.mandatory.max(wire.weight);
                    slot.expected = slot.expected.max(wire.weight);
                } else {
                    let mut fraction = 0.;
                    for (i, &part) in shares.iter().enumerate() {
                        if mask & (1 << i) != 0 {
                            fraction += part
                        }
                    }
                    slot.expected = slot.expected.max(fraction * scale);
                }
            }
        }
        for slot in &self.slots {
            let gate = &mut self.gates[slot.gate];
            gate.expected += slot.expected;
            gate.reserved += slot.mandatory;
        }
    }

    fn sector(&self, pending: &[bool], risk: &[Risk]) -> Vec<(usize, End)> {
        let mut parts = vec![];
        let mut largest = 1;
        let mut densest: f64 = 0.;
        for part in &self.components {
            let mut pads = BTreeSet::new();
            let mut urgency = 0.;
            let mut n = 0;
            for &(w, end) in &part.members {
                if pending[w] {
                    pads.insert(end.pad);
                    urgency += risk[w].urgency();
                    n += 1;
                }
            }
            if n > 0 {
                largest = largest.max(pads.len());
                densest = densest.max(part.density);
                parts.push((part, pads.len(), urgency / n as f64));
            }
        }
        let mut best = -1.;
        let mut winner = None;
        for (part, count, urgency) in parts {
            let priority = 0.40 * count as f64 / largest as f64
                + 0.25 * part.density / densest.max(EPS)
                + urgency;
            if priority > best {
                best = priority;
                winner = Some(part);
            }
        }
        let Some(part) = winner else { return vec![] };
        let mut ends: Vec<_> = part
            .members
            .iter()
            .copied()
            .filter(|&(w, _)| pending[w])
            .collect();
        // First choose the most constrained pending pin, then keep a window of
        // consecutive pins on that same side. Do not pin an entire component.
        let anchor = ends
            .iter()
            .copied()
            .min_by(|(a, ea), (b, eb)| {
                risk[*b]
                    .urgency()
                    .total_cmp(&risk[*a].urgency())
                    .then(ea.side.cmp(&eb.side))
                    .then(a.cmp(b))
            })
            .unwrap();
        ends.retain(|(_, e)| e.side == anchor.1.side);
        ends.sort_by(|(a, p), (b, q)| {
            p.position
                .total_cmp(&q.position)
                .then_with(|| p.target.total_cmp(&q.target))
                .then(a.cmp(b))
        });
        let mut seen = BTreeSet::new();
        ends.retain(|(w, _)| seen.insert(*w));
        let pos = ends.iter().position(|&(w, _)| w == anchor.0).unwrap();
        let start = pos
            .saturating_sub(BASE / 2)
            .min(ends.len().saturating_sub(BASE));
        ends.into_iter().skip(start).take(BASE).collect()
    }

    fn plan(
        &mut self,
        ids: &[usize],
        live: &[(&[f64], &[f64])],
        budget_ms: u64,
    ) -> Result<Reply, &'static str> {
        let started = Instant::now();
        let mut pending = vec![false; self.wires.len()];
        for id in ids {
            pending[*self
                .ids
                .get(id)
                .ok_or("wire not registered with coordinator")?] = true;
        }
        self.refresh(live, &pending)?;
        let mut risk = vec![Risk::default(); pending.len()];
        self.forecast(&pending, &mut risk);
        for gate in &mut self.gates {
            gate.pressure();
            let pressure = gate.fraction().clamp(0., 1.);
            for &w in &gate.users {
                if pending[w] {
                    risk[w].pressure = risk[w].pressure.max(pressure)
                }
            }
        }
        let mut group = self.sector(&pending, &risk);
        let base = group.len();
        let mut triggered = false;
        let mut protected = 0;
        for &(w, _) in &group {
            pending[w] = false
        }
        let mut neighbours = vec![0usize; pending.len()];
        let mut observed = BTreeSet::new();
        let mut visited = 0;
        // Expand along the contested corridor only, not to all wires in a box.
        while visited < group.len() {
            let w = group[visited].0;
            visited += 1;
            for &(s, _) in &self.wires[w].coverage {
                let g = self.slots[s].gate;
                let gate = &self.gates[g];
                if !(gate.hot || gate.protected) || !observed.insert(g) {
                    continue;
                }
                if !gate.users.iter().any(|&j| pending[j]) {
                    continue;
                }
                triggered |= gate.fraction() >= 0.85;
                protected += usize::from(gate.protected);
                for &j in &gate.users {
                    if pending[j] {
                        neighbours[j] += 1 + usize::from(gate.protected)
                    }
                }
            }
            if visited == group.len() && group.len() < EXPANDED {
                let next = (0..pending.len())
                    .filter(|&j| pending[j] && neighbours[j] > 0)
                    .min_by(|&a, &b| {
                        risk[b]
                            .urgency()
                            .total_cmp(&risk[a].urgency())
                            .then(neighbours[b].cmp(&neighbours[a]))
                            .then(a.cmp(&b))
                    });
                if let Some(j) = next {
                    let ends = self.wires[j].ends;
                    let end = if group.iter().any(|&(_, p)| p.owner == ends[1].owner) {
                        ends[1]
                    } else {
                        ends[0]
                    };
                    group.push((j, end));
                    pending[j] = false;
                }
            }
        }
        self.forecast(&pending, &mut risk);
        // Spend branches on scarce choices first, then in pad order. Paths
        // without candidates still go back to the normal multilayer finder.
        let mut search_order: Vec<_> = group
            .iter()
            .copied()
            .filter(|&(w, _)| !self.wires[w].routes.is_empty())
            .collect();
        search_order.sort_by_key(|&(w, _)| self.wires[w].routes.len());
        let mut search = Search::new(
            self,
            &search_order,
            started,
            Duration::from_millis(budget_ms),
        );
        search.run();
        let mut changed = 0;
        let mut inversions = 0;
        let mut selected = BTreeMap::new();
        for (i, &(w, _)) in search_order.iter().enumerate() {
            let ci = search.best[i];
            changed += usize::from(ci != 0);
            selected.insert(w, search.wires[w].routes[ci].index);
            for j in 0..i {
                inversions += usize::from(search.inverted(i, ci, j, search.best[j]));
            }
        }
        let stats = BTreeMap::from([
            ("triggered85".into(), usize::from(triggered)),
            ("protected".into(), protected),
            ("expanded".into(), group.len() - base),
            ("nodes".into(), search.nodes),
            ("truncated".into(), usize::from(search.truncated)),
            ("changed".into(), changed),
            ("inversions".into(), inversions),
            ("no_candidates".into(), group.len() - search_order.len()),
        ]);
        Ok((
            group
                .iter()
                .map(|&(w, _)| (search.wires[w].id, selected.get(&w).copied()))
                .collect(),
            stats,
        ))
    }
}

// Lower bounds use nonnegative incremental overflow and pair conflicts. An
// exhausted budget returns the incumbent, never a partial assignment.
#[derive(Clone, Copy, Default)]
struct Score {
    lost_room: f64,
    cost: f64,
}
impl Score {
    fn better(self, other: Self) -> bool {
        self.lost_room + EPS < other.lost_room
            || ((self.lost_room - other.lost_room).abs() <= EPS && self.cost + EPS < other.cost)
    }
}
struct Search<'a> {
    wires: &'a [Wire],
    group: &'a [(usize, End)],
    costs: &'a Costs,
    lambda: f64,
    slots: &'a mut [Slot],
    gates: &'a mut [Gate],
    undo: Vec<(usize, f64, f64, f64)>,
    suffix: [f64; EXPANDED + 1],
    current: [usize; EXPANDED],
    best: [usize; EXPANDED],
    score: Score,
    nodes: usize,
    truncated: bool,
    started: Instant,
    budget: Duration,
}
impl<'a> Search<'a> {
    fn new(
        coordinator: &'a mut Coordinator37,
        group: &'a [(usize, End)],
        started: Instant,
        budget: Duration,
    ) -> Self {
        let mut suffix = [0.; EXPANDED + 1];
        for (i, &(w, _)) in group.iter().enumerate().rev() {
            suffix[i] = suffix[i + 1]
                + coordinator.wires[w]
                    .routes
                    .iter()
                    .map(|r| r.cost)
                    .fold(f64::INFINITY, f64::min);
        }
        Self {
            wires: &coordinator.wires,
            group,
            costs: &coordinator.costs,
            lambda: coordinator.lambda_conf,
            slots: &mut coordinator.slots,
            gates: &mut coordinator.gates,
            undo: vec![],
            suffix,
            current: [0; EXPANDED],
            best: [0; EXPANDED],
            score: Score::default(),
            nodes: 0,
            truncated: false,
            started,
            budget,
        }
    }

    fn inverted(&self, i: usize, ci: usize, j: usize, cj: usize) -> bool {
        let (w, a) = self.group[i];
        let (v, b) = self.group[j];
        let x = &self.wires[w];
        let y = &self.wires[v];
        let layer = x.routes[ci].layer;
        (x.net < 0 || x.net != y.net)
            && layer.is_some()
            && layer == y.routes[cj].layer
            && a.inverted(b)
    }

    fn add(&mut self, i: usize, ci: usize, mut score: Score) -> Score {
        let wire = &self.wires[self.group[i].0];
        let path = &wire.routes[ci];
        self.current[i] = ci;
        score.cost += path.cost;
        for j in 0..i {
            let cj = self.current[j];
            let other = &self.wires[self.group[j].0];
            let pair = ordered_pair((wire.id, path.index), (other.id, other.routes[cj].index));
            let conflict = self.costs.get(&pair).copied().unwrap_or_default();
            // A measured crossing already prices the order inversion.
            let inversion = if self.inverted(i, ci, j, cj) { 0.5 } else { 0. };
            score.cost += self.lambda * conflict.max(inversion);
        }
        for &s in &path.slots {
            let slot = &mut self.slots[s];
            if slot.placed >= wire.weight {
                continue;
            }
            let gate = &mut self.gates[slot.gate];
            self.undo
                .push((s, slot.placed, gate.reserved, gate.expected));
            let old = (gate.reserved - gate.cap).max(0.);
            let predicted = (gate.expected - gate.cap).max(0.);
            gate.reserved += (wire.weight - slot.placed.max(slot.mandatory)).max(0.);
            gate.expected += (wire.weight - slot.placed.max(slot.expected)).max(0.);
            slot.placed = wire.weight;
            let delta = (gate.reserved - gate.cap).max(0.) - old;
            // Compare loss of space for unique exits and already placed copper
            // before soft terms. There is no hard veto, even in overfull groups.
            score.lost_room += delta;
            let extra = (gate.expected - gate.cap).max(0.) - predicted;
            score.cost += self.lambda * (extra - delta).max(0.);
        }
        score
    }

    fn restore(&mut self, mark: usize) {
        while self.undo.len() > mark {
            let (s, placed, reserved, expected) = self.undo.pop().unwrap();
            let slot = &mut self.slots[s];
            slot.placed = placed;
            let gate = &mut self.gates[slot.gate];
            gate.reserved = reserved;
            gate.expected = expected;
        }
    }

    fn run(&mut self) {
        let mut incumbent = Score::default();
        for i in 0..self.group.len() {
            incumbent = self.add(i, 0, incumbent)
        }
        self.score = incumbent;
        self.restore(0);
        self.branch(0, Score::default());
    }

    fn branch(&mut self, i: usize, score: Score) {
        if i == self.group.len() {
            if score.better(self.score) {
                self.score = score;
                self.best = self.current;
            }
            return;
        }
        let bound = Score {
            cost: score.cost + self.suffix[i],
            ..score
        };
        if !bound.better(self.score) {
            return;
        }
        for ci in 0..self.wires[self.group[i].0].routes.len() {
            if self.nodes >= MAX_NODES
                || (self.nodes % 32 == 0 && self.started.elapsed() >= self.budget)
            {
                self.truncated = true;
                break;
            }
            self.nodes += 1;
            let mark = self.undo.len();
            let next = self.add(i, ci, score);
            self.branch(i + 1, next);
            self.restore(mark);
            if self.truncated {
                break;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn wire(id: usize, options: &[usize]) -> Input {
        let y = id as f64;
        (
            id,
            id as i64,
            1.,
            (id as i64, "source".into(), 1., y, 0., y),
            (100 + id as i64, format!("sink-{id}"), 10., y, 11., y),
            options
                .iter()
                .enumerate()
                .map(|(i, g)| (1. + 0.1 * i as f64, vec![*g]))
                .collect(),
            (!options.is_empty()).then_some(0),
        )
    }

    fn planner(rows: Vec<Input>, conflicts: Vec<Pair>) -> Coordinator37 {
        Coordinator37::new(rows, conflicts, 100, 0.4, 10.).unwrap()
    }

    #[test]
    fn chain_preserves_last_exit_in_all_24_orders() {
        let rows = [
            wire(1, &[0, 1]),
            wire(2, &[1, 2]),
            wire(3, &[2, 3]),
            wire(4, &[0]),
        ];
        let mut orders = 0;
        for a in 0..4 {
            for b in 0..4 {
                for c in 0..4 {
                    for d in 0..4 {
                        let order = BTreeSet::from([a, b, c, d]);
                        if order.len() != 4 {
                            continue;
                        }
                        let mut planner = planner(
                            [a, b, c, d]
                                .iter()
                                .map(|&i: &usize| rows[i].clone())
                                .collect(),
                            vec![],
                        );
                        let (chosen, stats) = planner
                            .plan(&[4, 2, 1, 3], &[(&[1.; 4], &[0.; 4])], 1000)
                            .unwrap();
                        assert_eq!(
                            chosen,
                            vec![(1, Some(1)), (2, Some(1)), (3, Some(1)), (4, Some(0))]
                        );
                        assert_eq!(stats["changed"], 3);
                        assert!(planner.slots.iter().all(|s| s.placed == 0.));
                        orders += 1;
                    }
                }
            }
        }
        assert_eq!(orders, 24);
    }

    #[test]
    fn live_weights_and_restoration_do_not_retain_the_previous_group() {
        let mut a = wire(1, &[0, 1]);
        a.2 = 1.4;
        let mut p = planner(vec![a], vec![]);
        for (load, expected) in [(0., 0), (0.7, 1), (0., 0)] {
            let (chosen, _) = p.plan(&[1], &[(&[2., 2.], &[load, 0.])], 1000).unwrap();
            assert_eq!(chosen, vec![(1, Some(expected))]);
        }
    }

    #[test]
    fn identities_survive_no_candidates_and_no_time() {
        let mut p = planner(vec![wire(1, &[0, 1]), wire(2, &[0]), wire(3, &[])], vec![]);
        let (chosen, stats) = p.plan(&[2, 1, 3], &[(&[1.; 2], &[0.; 2])], 0).unwrap();
        assert_eq!(chosen, vec![(1, Some(0)), (2, Some(0)), (3, None)]);
        assert_eq!(stats["truncated"], 1);
        assert_eq!(stats["no_candidates"], 1);
        assert!(p.slots.iter().all(|s| s.placed == 0.));
        let (chosen, _) = p.plan(&[1, 2], &[(&[1.; 2], &[0.; 2])], 1000).unwrap();
        assert_eq!(chosen[0], (1, Some(1)));
    }

    #[test]
    fn distinct_anonymous_owners_only_group_on_a_shared_bottleneck() {
        let mut rows = vec![];
        for id in 0..15 {
            let mut row = wire(id, &[0]);
            row.3 .1.clear();
            row.4 .1.clear();
            rows.push(row);
        }
        let mut p = planner(rows, vec![]);
        assert_eq!(p.components.len(), 30);
        let (chosen, stats) = p
            .plan(&(0..15).collect::<Vec<_>>(), &[(&[15.], &[0.])], 1000)
            .unwrap();
        assert_eq!(chosen.len(), EXPANDED);
        assert_eq!(stats["expanded"], EXPANDED - 1);
        assert_eq!(stats["triggered85"], 1);
        assert!(stats["protected"] > 0);
    }

    #[test]
    fn a_shared_trunk_is_not_charged_twice() {
        let a = wire(1, &[0]);
        let mut b = wire(2, &[0, 1]);
        b.1 = a.1;
        let mut p = planner(vec![a, b], vec![]);
        let (chosen, _) = p.plan(&[1, 2], &[(&[1.; 2], &[0.; 2])], 1000).unwrap();
        assert_eq!(chosen[1], (2, Some(0)));
        assert_eq!(p.slots.len(), 2);
    }

    #[test]
    fn keep_incumbent_when_deduplicating_and_honor_pair_table() {
        let mut b = wire(2, &[1, 1, 2]);
        b.6 = Some(1);
        let mut p = planner(vec![wire(1, &[0]), b], vec![(2, 1, 1, 0, 1.)]);
        assert_eq!(p.wires[1].routes.len(), 2);
        let (chosen, stats) = p.plan(&[1, 2], &[(&[2.; 3], &[0.; 3])], 1000).unwrap();
        assert_eq!(chosen[1], (2, Some(2)));
        assert_eq!(stats["changed"], 1);
    }

    #[test]
    fn thresholds_have_hysteresis() {
        let mut g = Gate {
            cap: 100.,
            ..Gate::default()
        };
        for (fill, hot) in [
            (84., false),
            (85., true),
            (76., true),
            (70., true),
            (69., false),
            (81., false),
        ] {
            g.expected = fill;
            g.pressure();
            assert_eq!(g.hot, hot)
        }
    }

    #[test]
    fn avoid_inverted_destinations_on_the_same_layer() {
        let a = wire(1, &[0]);
        let mut b = wire(2, &[1, 101]);
        b.4 .3 = 0.;
        let mut p = planner(vec![a, b], vec![]);
        let (chosen, stats) = p
            .plan(&[1, 2], &[(&[2.; 2], &[0.; 2]), (&[2.; 2], &[0.; 2])], 1000)
            .unwrap();
        assert_eq!(chosen[1], (2, Some(1)));
        assert_eq!(stats["inversions"], 0);
    }
}
