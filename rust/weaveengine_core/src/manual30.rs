//! Interactive PCB geometry in millimetres. No editor state is mutated here.
//! A row is a trace on the active layer, in drawing order. A batch is atomic.
//! The caller checks the resulting batch against the entire physical board.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};
type Pt = (f64, f64);
type Path = Vec<Pt>;
type Row = (i64, i64, f64, Path, bool); // id, net, drawn width, path, locked
type Batch = Vec<(i64, Path)>;
type Reply = (Batch, String);
const EPS: f64 = 1e-9;
const MAX_COUNT: usize = 5;

/// Start permissions belong to the two actual pads of each open airwire.
/// Contacts on other, already routed branches are valid destinations only.
/// An edit removes affected permissions *before* the UI can read them again.
#[pyclass]
pub struct ManualOrigins {
    planes: BTreeSet<i64>,
    pours: Vec<(i64, i64)>,
    dirty: BTreeSet<i64>,
    edges: BTreeMap<i64, Vec<(i64, i64)>>,
}

#[pymethods]
impl ManualOrigins {
    #[new]
    fn new(planes: Vec<i64>, pours: Vec<(i64, i64)>) -> Self {
        Self {
            planes: planes.into_iter().collect(),
            pours,
            dirty: BTreeSet::new(),
            edges: BTreeMap::new(),
        }
    }

    fn refresh(&mut self, net: i64, pairs: Vec<(i64, i64)>) {
        self.dirty.remove(&net);
        if pairs.is_empty() {
            self.edges.remove(&net);
        } else {
            self.edges.insert(net, pairs);
        }
    }

    fn invalidate(&mut self, tracks: Vec<(i64, i64)>, vias: Vec<i64>) {
        if tracks.is_empty() && vias.is_empty() {
            return; // lock toggle
        }
        self.dirty.extend(tracks.iter().map(|&(net, _)| net));
        self.dirty.extend(vias.iter().copied());
        // A through-hole can change the fill on any layer. Copper in the
        // same layer can change the partition of a different net's plane.
        for &plane in &self.planes {
            if !vias.is_empty()
                || self
                    .pours
                    .iter()
                    .any(|&(n, layer)| n == plane && tracks.iter().any(|&(_, l)| layer == l))
            {
                self.dirty.insert(plane);
            }
        }
        self.edges.retain(|net, _| !self.dirty.contains(net));
    }

    fn dirty_signals(&self) -> Vec<i64> {
        self.dirty.difference(&self.planes).copied().collect()
    }

    fn needs_check(&self, net: i64) -> bool {
        self.dirty.contains(&net)
    }

    fn stale(&self) -> bool {
        !self.dirty.is_empty()
    }

    fn pairs(&self) -> Vec<(i64, i64, i64)> {
        self.edges
            .iter()
            .flat_map(|(&net, v)| v.iter().map(move |&(a, b)| (net, a, b)))
            .collect()
    }

    fn can_start(&self, kind: &str, net: i64, id: i64) -> bool {
        kind == "pad"
            && net >= 0
            && self
                .edges
                .get(&net)
                .is_some_and(|pairs| pairs.iter().any(|&(a, b)| a != b && (id == a || id == b)))
    }
}

// Positive reserve against SES grid rounding, never subtracted from the DRC.
const RESERVE: f64 = 0.000_002;
fn sub(a: Pt, b: Pt) -> Pt {
    (a.0 - b.0, a.1 - b.1)
}
fn add(a: Pt, b: Pt) -> Pt {
    (a.0 + b.0, a.1 + b.1)
}
fn mul(a: Pt, k: f64) -> Pt {
    (a.0 * k, a.1 * k)
}
fn dot(a: Pt, b: Pt) -> f64 {
    a.0 * b.0 + a.1 * b.1
}
fn cross(a: Pt, b: Pt) -> f64 {
    a.0 * b.1 - a.1 * b.0
}
fn length(a: Pt) -> f64 {
    a.0.hypot(a.1)
}
fn valid(a: Pt) -> bool {
    a.0.is_finite() && a.1.is_finite()
}
fn foot(p: Pt, a: Pt, b: Pt) -> Pt {
    let d = sub(b, a);
    let t = (dot(sub(p, a), d) / dot(d, d).max(EPS * EPS)).clamp(0., 1.);
    add(a, mul(d, t))
}
fn push_pt(path: &mut Path, p: Pt) {
    if path.last().is_none_or(|&a| length(sub(a, p)) > EPS) {
        path.push(p)
    }
}

#[pyfunction]
#[pyo3(signature=(start,end,alternate=false))]
pub fn manual_path(start: Pt, end: Pt, alternate: bool) -> Path {
    if !valid(start) || !valid(end) {
        return vec![];
    }
    let (dx, dy) = sub(end, start);
    let k = dx.abs().min(dy.abs());
    let diag = (k * dx.signum(), k * dy.signum());
    let corner = if alternate {
        add(start, diag)
    } else {
        sub(end, diag)
    };
    let mut out = vec![start];
    if length(sub(end, corner)) > EPS {
        push_pt(&mut out, corner)
    }
    push_pt(&mut out, end);
    out
}

#[pyfunction]
pub fn manual_nearest(points: Path, point: Pt) -> (usize, Pt, f64) {
    let mut found = (0, point, f64::INFINITY);
    for (i, seg) in points.windows(2).enumerate() {
        let p = foot(point, seg[0], seg[1]);
        let distance = length(sub(p, point));
        if distance < found.2 {
            found = (i, p, distance)
        }
    }
    found
}

// A cut may leave zero, one or two runs. Never bridge the cut or move a pad.
#[pyfunction]
pub fn manual_split(points: Path, segment: usize) -> Vec<Path> {
    if segment >= points.len().saturating_sub(1) {
        return vec![points];
    }
    [&points[..=segment], &points[segment + 1..]]
        .into_iter()
        .filter(|s| s.len() >= 2)
        .map(<[Pt]>::to_vec)
        .collect()
}

#[pyfunction]
pub fn manual_drill_ok(
    drill: f64,
    diameter: f64,
    minimum_drill: f64,
    minimum_diameter: f64,
    minimum_annulus: f64,
    hole_gap: f64,
    holes: Vec<(f64, f64)>,
) -> bool {
    [
        drill,
        diameter,
        minimum_drill,
        minimum_diameter,
        minimum_annulus,
        hole_gap,
    ]
    .iter()
    .all(|v| v.is_finite() && *v >= 0.)
        && drill > 0.
        && diameter > drill
        && drill + EPS >= minimum_drill
        && diameter + EPS >= minimum_diameter
        && (diameter - drill) * 0.5 + EPS >= minimum_annulus
        && holes.iter().all(|&(distance, other)| {
            other.is_finite()
                && other >= 0.
                && distance.is_finite()
                && distance + EPS >= hole_gap + (drill + other) * 0.5
        })
}

// Distances to the *whole sweep* of a drag protect against fast pointer jumps.
// In the frame of the selected segment a swept region is a trapezoid.
fn segments_close(a: Pt, b: Pt, c: Pt, d: Pt, space: f64) -> bool {
    if a.0.max(b.0) + space < c.0.min(d.0)
        || a.0.min(b.0) > c.0.max(d.0) + space
        || a.1.max(b.1) + space < c.1.min(d.1)
        || a.1.min(b.1) > c.1.max(d.1) + space
    {
        return false;
    }
    let (u, v) = (sub(b, a), sub(d, c));
    let z = cross(u, v);
    if z.abs() > 1e-18 {
        let k = cross(sub(c, a), v) / z;
        let h = cross(sub(c, a), u) / z;
        if (0.0..=1.).contains(&k) && (0.0..=1.).contains(&h) {
            return true;
        }
    }
    [(a, c, d), (b, c, d), (c, a, b), (d, a, b)]
        .iter()
        .any(|&(p, x, y)| length(sub(foot(p, x, y), p)) < space - EPS)
}

#[derive(Clone, Copy)]
struct Run {
    row: usize,
    seg: usize,
    left: f64,
    right: f64,
    y: f64,
    reversed: bool,
}
#[derive(Clone, Copy)]
struct Lane {
    run: Run,
    top: f64,
    // Amount by which both ends of this plateau extend beyond the primary
    // plateau. The 45-degree shoulders also need full normal clearance.
    overhang: f64,
}
impl Lane {
    fn rise(&self) -> f64 {
        self.top - self.run.y
    }
    fn trapezoid(&self, lo: f64, hi: f64) -> [Pt; 4] {
        let a = lo - self.overhang;
        let b = hi + self.overhang;
        [
            (a - self.rise(), self.run.y),
            (a, self.top),
            (b, self.top),
            (b + self.rise(), self.run.y),
        ]
    }
}

fn swept(p: Pt, q: Pt, t: &[Pt; 4], space: f64) -> bool {
    if p.1.min(q.1) >= t[1].1 + space - EPS
        || p.1.max(q.1) <= t[0].1 - space + EPS
        || p.0.max(q.0) <= t[0].0 - space + EPS
        || p.0.min(q.0) >= t[3].0 + space - EPS
    {
        return false;
    }
    let inside = |x: Pt| {
        x.1 >= t[0].1
            && x.1 <= t[1].1
            && x.0 >= t[0].0 + x.1 - t[0].1
            && x.0 <= t[3].0 - x.1 + t[0].1
    };
    inside(p) || inside(q) || (0..4).any(|i| segments_close(t[i], t[(i + 1) % 4], p, q, space))
}

struct Drag<'a> {
    rows: &'a [Row],
    origin: Pt,
    tangent: Pt,
    normal: Pt,
    distance: f64,
    clearance: f64,
    reserve: f64,
    limit: usize,
    selected: Run,
    others: Vec<Run>,
}
impl<'a> Drag<'a> {
    fn new(
        rows: &'a [Row],
        wire: i64,
        segment: usize,
        target: Pt,
        clearance: f64,
        limit: usize,
    ) -> Result<Self, String> {
        let mut ids = BTreeSet::new();
        if !valid(target)
            || !clearance.is_finite()
            || clearance < 0.
            || limit == 0
            || rows.iter().any(|r| {
                !ids.insert(r.0) || !r.2.is_finite() || r.2 <= 0. || r.3.iter().any(|&p| !valid(p))
            })
        {
            return Err("Geometria ou limite inválido".into());
        }
        let idx = rows
            .iter()
            .position(|r| r.0 == wire)
            .ok_or("Trilha ausente")?;
        let row = &rows[idx];
        if row.4 {
            return Err("Trilha selecionada está bloqueada".into());
        }
        if segment >= row.3.len().saturating_sub(1) {
            return Err("Segmento ausente".into());
        }
        let origin = row.3[segment];
        let v = sub(row.3[segment + 1], origin);
        let len = length(v);
        if len <= EPS || !len.is_finite() {
            return Err("Segmento sem extensão".into());
        }
        let tangent = mul(v, 1. / len);
        let n = (-tangent.1, tangent.0);
        let y = dot(sub(target, origin), n);
        if !y.is_finite() || y.abs() < EPS {
            return Err("".into());
        }
        let normal = mul(n, y.signum());
        let selected = Run {
            row: idx,
            seg: segment,
            left: 0.,
            right: len,
            y: 0.,
            reversed: false,
        };
        let mut ctx = Self {
            rows,
            origin,
            tangent,
            normal,
            distance: y.abs(),
            clearance,
            reserve: RESERVE,
            limit: limit.min(MAX_COUNT),
            selected,
            others: vec![],
        };
        // Sort by original order along the normal. Motion only propagates in this
        // direction, so a single forward sweep suffices regardless of input order.
        for (i, r) in rows.iter().enumerate() {
            if i == idx {
                continue;
            }
            for (j, seg) in r.3.windows(2).enumerate() {
                let a = ctx.local(seg[0]);
                let b = ctx.local(seg[1]);
                let (left, right) = (a.0.min(b.0), a.0.max(b.0));
                if (a.1 - b.1).abs() > EPS
                    || right - left <= EPS
                    || a.1 <= EPS
                    || right <= 0.
                    || left >= len
                {
                    continue;
                }
                ctx.others.push(Run {
                    row: i,
                    seg: j,
                    left,
                    right,
                    y: a.1,
                    reversed: a.0 > b.0,
                });
            }
        }
        ctx.others.sort_by(|a, b| {
            a.y.total_cmp(&b.y)
                .then(rows[a.row].0.cmp(&rows[b.row].0))
                .then(a.seg.cmp(&b.seg))
        });
        Ok(ctx)
    }
    fn local(&self, p: Pt) -> Pt {
        let q = sub(p, self.origin);
        (dot(q, self.tangent), dot(q, self.normal))
    }
    fn world(&self, p: Pt) -> Pt {
        add(
            self.origin,
            add(mul(self.tangent, p.0), mul(self.normal, p.1)),
        )
    }
    fn pitch(&self, i: usize, j: usize) -> f64 {
        self.clearance + (self.rows[i].2 + self.rows[j].2) * 0.5
    }
    fn stubs(&self, lo: f64, hi: f64) -> (f64, f64) {
        // Leave a short straight at both anchors, especially at rows of pads.
        // Shrink the stubs instead of taking away the drag range on short runs.
        let stub = (self.rows[self.selected.row].2 + self.clearance).min(0.2 * (hi - lo));
        (lo + stub, hi - stub)
    }
    fn crosses_still(&self, row: usize, moving: Option<usize>, trap: &[Pt; 4], gap: f64) -> bool {
        // Hide just the segment that travels with us. Its fixed neighbouring
        // tails remain obstacles throughout the drag, even on a moving trace.
        self.rows[row]
            .3
            .windows(2)
            .enumerate()
            .any(|(k, w)| Some(k) != moving && swept(self.local(w[0]), self.local(w[1]), trap, gap))
    }

    fn lanes(&self, d: f64) -> Result<(Vec<Lane>, f64, f64), String> {
        let first = Lane {
            run: self.selected,
            top: d,
            overhang: 0.,
        };
        let mut lanes = vec![first];
        let (mut lo, mut hi) = (d, self.selected.right - d);
        if hi - lo < EPS {
            return Err("Sem espaço para manter os extremos fixos".into());
        }
        for &run in &self.others {
            let b = &self.rows[run.row];
            let mut next = Lane {
                run,
                top: run.y,
                overhang: 0.,
            };
            for lane in &lanes {
                let i = lane.run.row;
                if lane.run.y >= run.y || self.rows[i].1 == b.1 {
                    continue;
                }
                let gap = self.pitch(i, run.row);
                if lane.top + gap <= run.y + EPS {
                    continue;
                }
                let (left, right) = self.stubs(lo, hi);
                let t = lane.trapezoid(left, right);
                if !swept((run.left, run.y), (run.right, run.y), &t, gap) {
                    continue;
                }
                if b.4 {
                    return Err(format!("Trilha {} bloqueada", b.0));
                }
                if lanes.iter().any(|x| x.run.row == run.row) {
                    return Err(format!("Outro trecho da trilha {}", b.0));
                }
                if lanes.len() >= self.limit {
                    return Err(format!(
                        "Limite de {} trilha(s) • obstáculo na trilha {}",
                        self.limit, b.0
                    ));
                }
                // Propagate only the displacement left after the free gap is spent.
                let space = gap + self.reserve;
                next.top = next.top.max(lane.top + space);
                next.overhang = next
                    .overhang
                    .max(lane.overhang + (std::f64::consts::SQRT_2 - 1.) * space);
            }
            if next.top <= run.y + EPS {
                continue;
            }
            // Enforce a common plateau inside all anchored segments. Offset each
            // successive pair of ramps outwards, preserving the gap on diagonals.
            let margin = next.rise() + next.overhang;
            lo = lo.max(run.left + margin);
            hi = hi.min(run.right - margin);
            if hi - lo < EPS {
                return Err(format!("Extremos fixos da trilha {}", b.0));
            }
            lanes.push(next);
        }
        let (a, b) = self.stubs(lo, hi);
        Ok((lanes, a, b))
    }
    fn propose(&self, d: f64) -> Result<Batch, String> {
        let (lanes, lo, hi) = self.lanes(d)?;
        let mut batch = vec![];
        let mut strips = vec![];
        for lane in &lanes {
            let Run {
                row: i,
                seg: k,
                reversed,
                ..
            } = lane.run;
            let r = &self.rows[i];
            let trap = lane.trapezoid(lo, hi);
            // Check the full path of the drag, including angled and locked lines
            // completely crossed by the mouse between successive frames.
            for (j, b) in self.rows.iter().enumerate() {
                if b.1 == r.1 {
                    continue;
                }
                let gap = self.pitch(i, j);
                let moving = lanes.iter().find(|v| v.run.row == j).map(|v| v.run.seg);
                if self.crosses_still(j, moving, &trap, gap) {
                    return Err(format!("Passagem bloqueada pela trilha {}", b.0));
                }
            }
            let mut path = r.3[..=k].to_vec();
            let mut vertices = trap.map(|p| self.world(p));
            if reversed {
                vertices.reverse()
            }
            for p in vertices {
                if length(sub(p, r.3[k + 1])) > EPS {
                    push_pt(&mut path, p)
                }
            }
            path.extend_from_slice(&r.3[k + 1..]);
            // Reject a fold/crossing of this trace or an intrusion into its own
            // unchanged portion. Do not recheck unrelated old path pairs.
            let end = path.len() - (r.3.len() - k - 1);
            for a in k..end {
                let (p, q) = (path[a], path[a + 1]);
                if length(sub(q, p)) < EPS || !valid(p) || !valid(q) {
                    return Err("Segmento degenerado".into());
                }
                for (b, pair) in path.windows(2).enumerate() {
                    if a.abs_diff(b) > 1 && segments_close(p, q, pair[0], pair[1], 2. * EPS) {
                        return Err("A trilha dobraria sobre si mesma".into());
                    }
                }
            }
            strips.push((i, k, end));
            batch.push((r.0, path));
        }
        // Also check the parts outside each swept trapezoid, such as fixed tails
        // or a second branch of a neighbouring moved path.
        for (a, &(i, k, end)) in strips.iter().enumerate() {
            for (b, &(j, _, _)) in strips.iter().enumerate() {
                if a == b || self.rows[i].1 == self.rows[j].1 {
                    continue;
                }
                let pitch = self.pitch(i, j);
                for seg in batch[a].1[k..=end].windows(2) {
                    if batch[b]
                        .1
                        .windows(2)
                        .any(|q| segments_close(seg[0], seg[1], q[0], q[1], pitch))
                    {
                        return Err(format!("Folga insuficiente na trilha {}", self.rows[j].0));
                    }
                }
            }
        }
        Ok(batch)
    }
}

#[pyfunction]
pub fn manual_push(
    rows: Vec<Row>,
    wire: i64,
    segment: usize,
    target: Pt,
    clearance: f64,
    limit: usize,
) -> Reply {
    match Drag::new(&rows, wire, segment, target, clearance, limit)
        .and_then(|ctx| ctx.propose(ctx.distance))
    {
        Ok(batch) => (batch, String::new()),
        Err(msg) => (vec![], msg),
    }
}

// check() is the board's existing physical oracle. Never commit inside it.
// A nonempty reason may accompany the returned last safe displacement.
fn drag_with<F, E>(ctx: &Drag<'_>, mut check: F) -> Result<Reply, E>
where
    F: FnMut(&Batch) -> Result<String, E>,
{
    let (mut lo, mut hi) = (0., ctx.distance);
    let mut reason = String::new();
    let mut safe = vec![];
    for attempt in 0..=17 {
        let d = if attempt == 0 { hi } else { (lo + hi) * 0.5 };
        match ctx.propose(d) {
            Ok(batch) => {
                let blocked = check(&batch)?;
                if blocked.is_empty() {
                    safe = batch;
                    lo = d;
                } else {
                    hi = d;
                    reason = blocked;
                }
            }
            Err(e) => {
                hi = d;
                reason = e
            }
        }
        // Submicron resolution without a full-board rebuild on each pointer event.
        if hi - lo < 0.000_05 {
            break;
        }
    }
    Ok((safe, reason))
}
#[pyfunction]
#[pyo3(signature=(rows,wire,segment,target,clearance,limit,check,grid_step=0.0))]
pub fn manual_drag(
    rows: Vec<Row>,
    wire: i64,
    segment: usize,
    target: Pt,
    clearance: f64,
    limit: usize,
    check: &Bound<'_, PyAny>,
    grid_step: f64,
) -> PyResult<Reply> {
    let mut ctx = match Drag::new(&rows, wire, segment, target, clearance, limit) {
        Ok(v) => v,
        Err(e) => return Ok((vec![], e)),
    };
    // Two rounded centreline points can approach by sqrt(2) grid steps,
    // rounded widths consume at most another half step between them.
    if !grid_step.is_finite() || grid_step < 0. {
        return Ok((vec![], "Resolução de saída inválida".into()));
    }
    ctx.reserve = RESERVE.max(2. * grid_step);
    drag_with(&ctx, |batch| check.call1((batch,))?.extract::<String>())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_pending_pad_endpoints_can_start() {
        let mut gate = ManualOrigins::new(vec![], vec![]);
        gate.refresh(7, vec![(2, 4), (4, 5)]);
        assert!(gate.can_start("pad", 7, 2) && gate.can_start("pad", 7, 5));
        assert!(!gate.can_start("pad", 7, 3));
        assert!(!gate.can_start("pad", 1, 4));
        for kind in ["trace", "via", "fixed"] {
            assert!(!gate.can_start(kind, 7, 2));
        }
        gate.invalidate(vec![(7, 0)], vec![]);
        assert!(!gate.can_start("pad", 7, 2));
        assert_eq!(gate.dirty_signals(), vec![7]);
        gate.refresh(7, vec![(4, 5)]);
        assert!(!gate.can_start("pad", 7, 2));
        assert!(gate.can_start("pad", 7, 5));
        gate.refresh(7, vec![]);
        assert!(gate.pairs().is_empty() && !gate.stale());
    }

    #[test]
    fn invalidate_adjacent_pours_and_all_layers_on_via() {
        let mut gate = ManualOrigins::new(vec![6, 9], vec![(6, 0), (9, 1)]);
        gate.refresh(6, vec![(2, 4)]);
        gate.refresh(9, vec![(7, 8)]);
        gate.invalidate(vec![], vec![]);
        assert!(!gate.stale());
        gate.invalidate(vec![(3, 0), (4, 0)], vec![]);
        assert_eq!(gate.dirty_signals(), vec![3, 4]);
        assert!(gate.needs_check(6) && !gate.needs_check(9));
        assert_eq!(gate.pairs(), vec![(9, 7, 8)]);
        gate.invalidate(vec![], vec![5]);
        assert!(gate.needs_check(9));
        assert!(gate.pairs().is_empty());
    }

    fn row(i: i64, y: f64) -> Row {
        (i, i, 0.2, vec![(0., y), (20., y)], false)
    }
    fn height(path: &[Pt]) -> f64 {
        path.iter().map(|p| p.1).fold(f64::NEG_INFINITY, f64::max)
    }
    #[test]
    fn path_ends_and_orthodiagonal_elbows() {
        assert_eq!(
            manual_path((0., 1.), (6., 3.), false),
            vec![(0., 1.), (4., 1.), (6., 3.)]
        );
        assert_eq!(
            manual_path((0., 1.), (6., 3.), true),
            vec![(0., 1.), (2., 3.), (6., 3.)]
        );
        assert_eq!(
            manual_path((2., 2.), (-1., -1.), false),
            vec![(2., 2.), (-1., -1.)]
        );
        assert_eq!(manual_path((3., 4.), (3., 4.), false), vec![(3., 4.)]);
    }
    #[test]
    fn snap_and_delete_the_selected_segment() {
        let p = vec![(0., 0.), (5., 0.), (5., 3.), (10., 3.)];
        assert_eq!(manual_nearest(p.clone(), (6., 1.)), (1, (5., 1.), 1.));
        assert_eq!(
            manual_split(p.clone(), 1),
            vec![p[..=1].to_vec(), p[2..].to_vec()]
        );
        assert_eq!(manual_split(p.clone(), 0), vec![p[1..].to_vec()]);
        assert!(manual_split(p[..2].to_vec(), 0).is_empty());
    }
    #[test]
    fn no_push_before_contact_then_only_propagate_the_deficit() {
        let rows = vec![row(1, 0.), row(2, 0.65), row(3, 1.30)];
        let (batch, _) = manual_push(rows.clone(), 1, 0, (10., 0.25), 0.2, 5);
        assert_eq!(batch.len(), 1);
        let (batch, why) = manual_push(rows, 1, 0, (10., 0.35), 0.2, 5);
        assert!(why.is_empty(), "{why}");
        assert_eq!(batch.len(), 2);
        assert!((height(&batch[1].1) - 0.75).abs() < 0.00001);
    }
    #[test]
    fn doglegs_keep_true_normal_spacing_at_five_lanes() {
        let mut rows: Vec<_> = (0..5).map(|i| row(i, 0.4 * i as f64)).collect();
        rows[2].3.reverse();
        let (batch, why) = manual_push(rows.clone(), 0, 0, (10., 1.8), 0.2, 5);
        assert!(why.is_empty(), "{why}");
        assert_eq!(batch.len(), 5);
        for (i, (id, path)) in batch.iter().enumerate() {
            assert_eq!(*id, i as i64);
            assert_eq!(path.first(), rows[i].3.first());
            assert_eq!(path.last(), rows[i].3.last());
            assert!((height(path) - (1.8 + 0.4 * i as f64)).abs() < 0.00001);
            for seg in path.windows(2) {
                let (dx, dy) = sub(seg[1], seg[0]);
                assert!(dy.abs() < EPS || (dy.abs() - dx.abs()).abs() < EPS);
                if i > 0 {
                    for p in batch[i - 1].1.windows(2) {
                        assert!(!segments_close(seg[0], seg[1], p[0], p[1], 0.4));
                    }
                }
            }
        }
        rows.reverse();
        assert_eq!(manual_push(rows, 0, 0, (10., 1.8), 0.2, 5).0, batch);
    }
    #[test]
    fn clamps_at_sixth_or_locked_lane_even_for_a_large_jump() {
        let rows: Vec<_> = (0..6).map(|i| row(i, 0.5 * i as f64)).collect();
        let ctx = Drag::new(&rows, 0, 0, (9., 4.), 0.2, 999).unwrap();
        let (batch, msg) = drag_with(&ctx, |_| Ok::<_, ()>(String::new())).unwrap();
        assert!(msg.contains("Limite de 5"), "{msg}");
        assert_eq!(batch.len(), 5);
        assert!((height(&batch[0].1) - 0.5).abs() < 0.0002);
        let mut lock = rows;
        lock[1].4 = true;
        let (none, msg) = manual_push(lock, 0, 0, (9., 4.), 0.2, 5);
        assert!(none.is_empty() && msg.contains("bloqueada"), "{msg}");
    }
    #[test]
    fn physical_callback_limits_drag_and_retains_last_batch() {
        let rows = vec![row(0, 0.), row(1, 0.7)];
        let ctx = Drag::new(&rows, 0, 0, (10., 1.5), 0.2, 5).unwrap();
        let (batch, msg) = drag_with(&ctx, |v| {
            Ok::<_, ()>(if height(&v[0].1) > 0.81 {
                "Pad fixo".into()
            } else {
                String::new()
            })
        })
        .unwrap();
        assert_eq!(msg, "Pad fixo");
        assert_eq!(batch.len(), 2);
        assert!((0.8099..=0.81).contains(&height(&batch[0].1)));
        assert_eq!(rows[0], row(0, 0.));
    }
    #[test]
    fn mixed_widths_and_reverse_direction() {
        let mut b = row(2, -0.8);
        b.2 = 0.4;
        let (batch, msg) = manual_push(vec![row(1, 0.), b], 1, 0, (4., -0.55), 0.2, 5);
        assert!(msg.is_empty(), "{msg}");
        assert_eq!(batch.len(), 2);
        assert!(batch[1].1.iter().any(|p| (p.1 + 1.05).abs() < 0.0001));
    }
    #[test]
    fn diagonal_drag_and_angled_obstacle_between_frames() {
        let mut r = row(0, 0.);
        r.3[1] = (10., 10.);
        let (batch, msg) = manual_push(vec![r], 0, 0, (4., 6.), 0.2, 5);
        assert!(msg.is_empty(), "{msg}");
        assert_eq!(batch.len(), 1);
        assert!(batch[0].1.iter().any(|p| (p.1 - p.0 - 2.).abs() < EPS));
        let mut obstacle = row(1, 1.);
        obstacle.3 = vec![(8., 1.), (9., 1.8)];
        let (batch, msg) = manual_push(vec![row(0, 0.), obstacle], 0, 0, (8., 3.), 0.2, 5);
        assert!(batch.is_empty() && msg.contains("bloqueada"), "{msg}");
    }
    #[test]
    fn stationary_tail_of_moving_neighbour_is_not_hidden() {
        let mut b = row(2, 0.6);
        b.3 = vec![(0., 0.6), (20., 0.6), (20., 1.8), (7., 1.8)];
        let rows = vec![row(1, 0.), b];
        let ctx = Drag::new(&rows, 1, 0, (10., 3.), 0.2, 5).unwrap();
        let trap = [(0.4, 0.), (3.4, 3.), (16.6, 3.), (19.6, 0.)];
        // The neighbour's first span moves with the drag. Its U return
        // still crosses the swept area regardless of its final position.
        assert!(ctx.crosses_still(1, Some(0), &trap, 0.4));
        let narrow = [(0.4, 0.), (1.2, 0.8), (18.8, 0.8), (19.6, 0.)];
        assert!(!ctx.crosses_still(1, Some(0), &narrow, 0.4));
        assert!(ctx.crosses_still(1, None, &narrow, 0.4));
    }
    #[test]
    fn pad_anchors_and_rounded_shoulders_clear_on_all_five_lanes() {
        let rows: Vec<_> = (0..5).map(|i| row(i, 0.5 * i as f64)).collect();
        let mut ctx = Drag::new(&rows, 0, 0, (10., 0.813717), 0.2, 5).unwrap();
        let step = 0.00001;
        ctx.reserve = 2. * step;
        let round = |p: Pt| ((p.0 / step).round() * step, (p.1 / step).round() * step);
        for d in [0.15, 0.21, 0.35, 0.46, ctx.distance] {
            let batch = ctx.propose(d).unwrap();
            if d > 0.4 {
                assert_eq!(batch.len(), 5)
            }
            assert!((height(&batch[0].1) - d).abs() < EPS);
            for (id, path) in &batch {
                for s in path.windows(2) {
                    let (u, v) = (round(s[0]), round(s[1]));
                    for row in &rows {
                        if row.0 == *id {
                            continue;
                        }
                        for &centre in &row.3 {
                            assert!(
                                length(sub(centre, foot(centre, u, v))) + EPS >= 0.14 + 0.1 + 0.2
                            );
                        }
                    }
                    for (j, other) in &batch {
                        if j >= id {
                            continue;
                        }
                        assert!(other.windows(2).all(|q| !segments_close(
                            u,
                            v,
                            round(q[0]),
                            round(q[1]),
                            0.4
                        )));
                    }
                }
            }
        }
    }
    #[test]
    fn drill_rules_and_nonfinite_values() {
        let ok = |d, diam, holes| manual_drill_ok(d, diam, 0.3, 0.6, 0.15, 0.25, holes);
        assert!(ok(0.3, 0.6, vec![(0.55, 0.3), (0.4, 0.)]));
        assert!(!ok(0.3, 0.6, vec![(0.5499, 0.3)]));
        assert!(!ok(0.4, 0.6, vec![]));
        assert!(!ok(f64::NAN, 0.6, vec![]));
        assert!(!ok(0.3, 0.6, vec![(f64::NAN, 0.3)]));
    }
}
