//! Static directional field on the original triangulation.
use numpy::{IntoPyArray, PyArray1, PyReadonlyArray1, PyReadonlyArray2};
use pyo3::{exceptions::PyValueError, prelude::*};
use std::collections::{BTreeMap, HashMap};

#[path = "model03.rs"]
mod model03;

type Point = (f64, f64);
type Bounds = (f64, f64, f64, f64);
type PadInput = (i64, Point, Vec<Vec<Point>>, bool);
type ComponentInput = (Point, Vec<i64>);
type FieldOutput<'py> = (
    Bound<'py, PyArray1<f32>>,
    Bound<'py, PyArray1<f32>>,
    f64,
    usize,
    usize,
    usize,
);

fn midpoint(a: Point, b: Point) -> Point {
    ((a.0 + b.0) * 0.5, (a.1 + b.1) * 0.5)
}
fn extent(points: impl Iterator<Item = Point>) -> Bounds {
    points.fold(
        (
            f64::INFINITY,
            f64::INFINITY,
            f64::NEG_INFINITY,
            f64::NEG_INFINITY,
        ),
        |(a, b, c, d), (x, y)| (a.min(x), b.min(y), c.max(x), d.max(y)),
    )
}
fn unit(a: Point, b: Point, minimum: f64) -> Option<Point> {
    let dx = a.0 - b.0;
    let dy = a.1 - b.1;
    let len = dx.hypot(dy);
    (len >= minimum && len > 0.).then(|| (dx / len, dy / len))
}

struct Segment {
    a: Point,
    dx: f64,
    dy: f64,
    reciprocal: f64,
}
impl Segment {
    fn new(a: Point, b: Point) -> Self {
        let dx = b.0 - a.0;
        let dy = b.1 - a.1;
        let len = dx * dx + dy * dy;
        Self {
            a,
            dx,
            dy,
            reciprocal: if len > 0. { 1. / len } else { 0. },
        }
    }
}
struct Pad {
    center: Point,
    bounds: Bounds,
    segments: Vec<Segment>,
    facing: Option<Point>,
    body: Option<Bounds>,
}

fn box_distance_squared(x: Point, rect: Bounds) -> f64 {
    let dx = (rect.0 - x.0).max(x.0 - rect.2).max(0.);
    let dy = (rect.1 - x.1).max(x.1 - rect.3).max(0.);
    dx * dx + dy * dy
}

fn crosses_body(a: Point, b: Point, rect: Bounds) -> bool {
    let (mut enter, mut exit) = (0.0_f64, 1.0_f64);
    for (p, q, min, max) in [(a.0, b.0, rect.0, rect.2), (a.1, b.1, rect.1, rect.3)] {
        let v = q - p;
        if v == 0. {
            if p <= min || p >= max {
                return false;
            }
        } else {
            let l = (min - p) / v;
            let h = (max - p) / v;
            enter = enter.max(l.min(h));
            exit = exit.min(l.max(h));
        }
    }
    exit > enter + 1e-9
}

impl Pad {
    fn contribution(&self, x: Point, reach: f64, base: f64) -> f64 {
        if box_distance_squared(x, self.bounds) >= reach * reach {
            return 0.;
        }
        let inside_box = box_distance_squared(x, self.bounds) == 0.;
        let mut inside = false;
        let mut distance = reach * reach;
        for s in &self.segments {
            let ux = x.0 - s.a.0;
            let uy = x.1 - s.a.1;
            let t = ((ux * s.dx + uy * s.dy) * s.reciprocal).clamp(0., 1.);
            let dx = ux - t * s.dx;
            let dy = uy - t * s.dy;
            distance = distance.min(dx * dx + dy * dy);
            if inside_box && ((s.a.1 > x.1) != (s.a.1 + s.dy > x.1)) && ux < s.dx * uy / s.dy {
                inside = !inside;
            }
        }
        let d = if inside { 0. } else { distance.sqrt() };
        let radial = (1. - d / reach).powi(2);
        let angular = match (self.facing, unit(x, self.center, 0.)) {
            (Some(u), Some(v)) => {
                let cone = (2. * (u.0 * v.0 + u.1 * v.1) - 1.).clamp(0., 1.);
                if cone > 0. && self.body.is_some_and(|r| crosses_body(self.center, x, r)) {
                    0.
                } else {
                    cone
                }
            }
            _ => 0.,
        };
        radial * (base + (1. - base) * angular)
    }
}

// Same row normal, nearest-pin tie break and outward sign as fanout._dogbones.
// The fanout can also try the opposite side. Only the first side defines the cone.
fn direction(
    id: i64,
    p: Point,
    center: Point,
    row: &[(i64, Point)],
    spacing: f64,
) -> Option<Point> {
    let radial = unit(p, center, 0.05)?;
    let closest = row
        .iter()
        .filter(|(other, _)| *other != id)
        .map(|&(other, q)| ((q.0 - p.0).hypot(q.1 - p.1), other, q))
        .min_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
    if let Some((pitch, _, q)) = closest {
        if pitch > 1e-9 && pitch < spacing {
            let (mut x, mut y) = ((q.0 - p.0) / pitch, (q.1 - p.1) / pitch);
            if x < -1e-9 || (x.abs() <= 1e-9 && y < 0.) {
                x = -x;
                y = -y;
            }
            return Some(if (p.0 - center.0) * (-y) + (p.1 - center.1) * x < 0. {
                (y, -x)
            } else {
                (-y, x)
            });
        }
    }
    Some(radial)
}

fn pads_for(pads: Vec<PadInput>, components: Vec<ComponentInput>, spacing: f64) -> Vec<Pad> {
    let on_layer: BTreeMap<_, _> = pads.iter().filter(|p| p.3).map(|p| (p.0, p.1)).collect();
    let by_id: BTreeMap<_, _> = pads.iter().map(|p| (p.0, p.1)).collect();
    let mut info = BTreeMap::new();
    for (center, ids) in components {
        let (a, b, c, d) = extent(ids.iter().filter_map(|id| by_id.get(id).copied()));
        // The envelope of pin centres keeps outward-facing pins outside the inner body.
        let body = (c - a > 0.1 && d - b > 0.1).then_some((a + 0.05, b + 0.05, c - 0.05, d - 0.05));
        let row: Vec<_> = ids
            .iter()
            .filter_map(|id| on_layer.get(id).map(|p| (*id, *p)))
            .collect();
        for &(id, p) in &row {
            let axis = match ids.len() {
                0 | 1 => None,
                2 => unit(p, center, 0.05),
                _ => direction(id, p, center, &row, spacing),
            };
            info.entry(id).or_insert((axis, body));
        }
    }
    let mut pads = pads;
    pads.sort_by_key(|p| p.0);
    pads.into_iter()
        .filter_map(|(id, center, rings, present)| {
            if !present {
                return None;
            }
            let bounds = extent(rings.iter().flatten().copied());
            if !bounds.0.is_finite() {
                return None;
            }
            let (facing, body) = info.get(&id).copied().unwrap_or_default();
            let segments = rings
                .iter()
                .flat_map(|ring| {
                    ring.iter()
                        .zip(ring.iter().cycle().skip(1))
                        .map(|(&a, &b)| Segment::new(a, b))
                })
                .collect();
            Some(Pad {
                center,
                bounds,
                segments,
                facing,
                body,
            })
        })
        .collect()
}

fn percentile95(mut values: Vec<f64>) -> f64 {
    if values.is_empty() {
        return 0.;
    }
    let rank = (values.len() * 95).div_ceil(100) - 1;
    *values.select_nth_unstable_by(rank, f64::total_cmp).1
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
#[pyo3(signature=(vx,vy,edge_v,edge_t,tri_e,kind,pads,components,reach,base,dogbone_rules,model03=false,preview=None,access=None))]
fn build_field<'py>(
    py: Python<'py>,
    vx: PyReadonlyArray1<f64>,
    vy: PyReadonlyArray1<f64>,
    edge_v: PyReadonlyArray2<i64>,
    edge_t: PyReadonlyArray2<i64>,
    tri_e: PyReadonlyArray2<i64>,
    kind: PyReadonlyArray1<i64>,
    pads: Vec<PadInput>,
    components: Vec<ComponentInput>,
    reach: f64,
    base: f64,
    dogbone_rules: Option<(f64, f64, f64)>,
    model03: bool,
    preview: Option<&Bound<'py, pyo3::types::PyList>>,
    access: Option<(f64,f64, BTreeMap<i64,f64>)>,
) -> PyResult<FieldOutput<'py>> {
    let (vx, vy) = (vx.as_slice()?, vy.as_slice()?);
    let (edges, adj, tris) = (edge_v.as_array(), edge_t.as_array(), tri_e.as_array());
    let kind = kind.as_slice()?;
    if !(reach.is_finite() && reach > 0. && (0.0..=1.0).contains(&base)) {
        return Err(PyValueError::new_err("invalid field parameters"));
    }
    let dogbone_spacing = dogbone_rules.map_or(0., |(diameter, clearance, pitch)| {
        (diameter + clearance).max(pitch)
    });
    let gaussian = (model03 && !vx.is_empty()).then(|| {
        model03::Field::build(
            &pads,
            &components,
            reach,
            extent(vx.iter().copied().zip(vy.iter().copied())),
        )
    });
    if let (Some(g), Some(output)) = (&gaussian, preview) {
        g.preview(output)?;
    }
    let exits=access.map(|(reach,gap,widths)| Exits::new(&pads,reach,gap,&widths));
    let pads = if model03 {
        Vec::new()
    } else {
        pads_for(pads, components, dogbone_spacing)
    };
    let cell = |v: f64| (v / reach).floor() as i64;
    let mut grid = HashMap::<(i64, i64), Vec<usize>>::new();
    for (i, p) in pads.iter().enumerate() {
        let (a, b, c, d) = p.bounds;
        for x in cell(a - reach)..=cell(c + reach) {
            for y in cell(b - reach)..=cell(d + reach) {
                grid.entry((x, y)).or_default().push(i);
            }
        }
    }
    let raw = |p: Point| -> f64 {
        if let Some(g) = &gaussian {
            let cost=g.at(p);
            return exits.as_ref().map_or(cost,|e|cost+(1.-cost).max(0.)*e.pressure(p));
        }
        grid.get(&(cell(p.0), cell(p.1)))
            .into_iter()
            .flatten()
            .map(|&i| pads[i].contribution(p, reach, base))
            .sum()
    };
    let verts: Vec<_> = vx.iter().zip(vy).map(|(&x, &y)| (x, y)).collect();
    let pts: Vec<_> = edges
        .outer_iter()
        .map(|e| (e[0] as usize, e[1] as usize))
        .collect();
    let mids: Vec<_> = pts
        .iter()
        .map(|&(a, b)| midpoint(verts[a], verts[b]))
        .collect();
    let at_vertex: Vec<_> = verts.iter().map(|&p| raw(p)).collect();
    let mut field = vec![0_f32; edges.nrows()];
    let mut ell = field.clone();
    let mut center = vec![0_f64; edges.nrows()];
    let mut positive = Vec::new();
    let mut count = 0;
    for i in 0..edges.nrows() {
        if kind[i] != 0 {
            continue;
        }
        count += 1;
        let mid = mids[i];
        let s = raw(mid);
        center[i] = s;
        if s > 0. {
            positive.push(s);
        }
        let (mut length, mut n) = (0., 0);
        for &t in adj.row(i) {
            if t < 0 {
                continue;
            }
            for &other in tris.row(t as usize) {
                if other == i as i64 || other < 0 {
                    continue;
                }
                let b = mids[other as usize];
                length += (mid.0 - b.0).hypot(mid.1 - b.1);
                n += 1;
            }
        }
        if n > 0 {
            ell[i] = (length / (n as f64)) as f32;
        }
    }
    let s95 = percentile95(positive);
    if s95 > 0. || model03 {
        let normalize = |s: f64| if model03 { s } else { (s / s95).min(1.) };
        for (i, &(a, b)) in pts.iter().enumerate() {
            if kind[i] == 0 {
                field[i] =
                    ((normalize(at_vertex[a]) + normalize(center[i]) + normalize(at_vertex[b]))
                        / 3.) as f32;
            }
        }
    }
    let high = field.iter().filter(|&&v| v > 0.5).count();
    let cold = field
        .iter()
        .zip(kind)
        .filter(|(v, k)| **k == 0 && **v < 0.2)
        .count();
    Ok((
        field.into_pyarray(py),
        ell.into_pyarray(py),
        s95,
        count,
        high,
        cold,
    ))
}

/// Limit the full exemption to one quarter of the field radius.
#[pyfunction]
pub(crate) fn repulsion_radius(fanout: f64, reach: f64) -> f64 {
    fanout.min(reach * 0.25)
}

pub(crate) fn cost(f: f32, ell: f32, point: Point, weight: f64, terminals: &[Point], radius: f64) -> f64 {
    if f == 0. || weight == 0. {
        return 0.;
    }
    let full = weight * f64::from(f) * f64::from(ell);
    if radius <= 0. {
        return full;
    }
    let d2 = terminals
        .iter()
        .map(|&(x, y)| (x - point.0).powi(2) + (y - point.1).powi(2))
        .fold(f64::INFINITY, f64::min);
    if d2 <= radius * radius {
        return 0.;
    }
    if d2 >= 4. * radius * radius {
        return full;
    }
    let t = d2.sqrt() / radius - 1.;
    full * t * t * (3. - 2. * t)
}

#[pyfunction]
fn repulsion_heat(
    field: PyReadonlyArray1<f32>,
    edges: PyReadonlyArray2<i64>,
    vx: PyReadonlyArray1<f64>,
    vy: PyReadonlyArray1<f64>,
) -> PyResult<Vec<Vec<(f64, f64, f64, f64)>>> {
    let (x, y) = (vx.as_slice()?, vy.as_slice()?);
    let mut bins = vec![Vec::new(); 16];
    for (&value, row) in field.as_slice()?.iter().zip(edges.as_array().outer_iter()) {
        if value <= 0. {
            continue;
        }
        let (a, b) = (row[0] as usize, row[1] as usize);
        bins[((value * 16.).ceil() as usize).clamp(1, 16) - 1].push((x[a], y[a], x[b], y[b]));
    }
    Ok(bins)
}

/// Lift the sparse search surcharges into the same existing A* cost buffer.
/// Newly appended via edges have no sample in the original triangulation.
#[pyfunction]
fn gate_cost<'py>(
    py: Python<'py>,
    field: PyReadonlyArray1<f32>,
    ell: PyReadonlyArray1<f32>,
    mids: PyReadonlyArray2<f64>,
    kind: PyReadonlyArray1<i64>,
    weight: f64,
    terminals: Vec<Point>,
    exemption: f64,
    overlay: Option<HashMap<usize, f64>>,
) -> PyResult<Bound<'py, PyArray1<f64>>> {
    let field = field.as_slice()?;
    let ell = ell.as_slice()?;
    let mids = mids.as_array();
    let kind = kind.as_slice()?;
    let mut out = vec![0.; mids.nrows()];
    let radius = exemption;
    for (i, ((&f, &l), mid)) in field.iter().zip(ell).zip(mids.outer_iter()).enumerate() {
        if kind[i] == 0 {
            out[i] = cost(f, l, (mid[0], mid[1]), weight, &terminals, radius);
        }
    }
    for (i, extra) in overlay.into_iter().flatten() {
        if let Some(v) = out.get_mut(i) {
            *v += extra;
        }
    }
    Ok(out.into_pyarray(py))
}

#[pyfunction]
fn repulsion_round(
    field: PyReadonlyArray1<f32>,
    ell: PyReadonlyArray1<f32>,
    mids: PyReadonlyArray2<f64>,
    paths: Vec<(Vec<usize>, Vec<Point>)>,
    weight: f64,
    exemption: f64,
) -> PyResult<(f64, f64, f64)> {
    let field = field.as_slice()?;
    let ell = ell.as_slice()?;
    let mids = mids.as_array();
    let mut total = 0.;
    let mut cold = 0.;
    let mut paid = 0.;
    for (gates, ends) in paths {
        for i in gates {
            if i >= field.len() || i >= mids.nrows() {
                continue;
            }
            let len = f64::from(ell[i]);
            total += len;
            if field[i] < 0.2 {
                cold += len;
            }
            paid += cost(
                field[i],
                ell[i],
                (mids[[i, 0]], mids[[i, 1]]),
                weight,
                &ends,
                exemption,
            );
        }
    }
    Ok((total, cold, paid))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(model03::model03_flow, m)?)?;
    m.add_function(wrap_pyfunction!(repulsion_heat, m)?)?;
    m.add_function(wrap_pyfunction!(repulsion_radius, m)?)?;
    m.add_function(wrap_pyfunction!(build_field, m)?)?;
    m.add_function(wrap_pyfunction!(gate_cost, m)?)?;
    m.add_function(wrap_pyfunction!(repulsion_round, m)?)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn pin() -> Pad {
        let ring = vec![(-1., -1.), (1., -1.), (1., 1.), (-1., 1.)];
        pads_for(vec![(0, (0., 0.), vec![ring], true)], vec![], 0.)
            .pop()
            .unwrap()
    }
    #[test]
    fn contour_and_range() {
        let p = pin();
        assert_eq!(p.contribution((0., 0.), 10., 1.), 1.);
        assert_eq!(p.contribution((6., 0.), 10., 1.), 0.25);
        assert_eq!(p.contribution((11., 0.), 10., 1.), 0.);
    }
    #[test]
    fn cone_and_occlusion() {
        let mut p = pin();
        p.facing = Some((1., 0.));
        let value = |point| p.contribution(point, 10., 0.25);
        assert!(value((5., 0.)) > value((4., 3.)) && value((4., 3.)) > value((-5., 0.)));
        assert_eq!(value((0., 5.)), value((-5., 0.)));
        assert_eq!(p.contribution((-5., 0.), 10., 0.), 0.);
        assert_eq!(
            p.contribution((-5., 0.), 10., 1.),
            p.contribution((5., 0.), 10., 1.)
        );
        p.body = Some((2., -1., 3., 1.));
        assert_eq!(p.contribution((5., 0.), 10., 0.), 0.);
    }
    #[test]
    fn percentile_and_center() {
        assert_eq!(percentile95(vec![]), 0.);
        assert_eq!(percentile95((1..=100).map(f64::from).collect()), 95.);
        assert!(unit((0.04, 0.), (0., 0.), 0.05).is_none());
    }
    #[test]
    fn dogbone_side() {
        let row = [(1, (1., 2.)), (2, (1.5, 2.))];
        assert_eq!(direction(1, row[0].1, (0., 0.), &row, 0.8), Some((0., 1.)));
        assert_eq!(direction(1, row[0].1, (0., 3.), &row, 0.8), Some((0., -1.)));
        assert_eq!(direction(1, row[0].1, (1., 2.), &row, 0.8), None);
    }
    #[test]
    fn fanout_ramp() {
        assert_eq!(repulsion_radius(6., 8.), 2.);
        let at = |x| cost(1., 1., (x, 0.), 2., &[(0., 0.), (10., 0.)], 2.);
        assert_eq!((at(2.), at(3.), at(4.), at(9.)), (0., 1., 2., 0.));
    }
}

// A soft reservation only where another pad limits escape width. Use
// the principal axis of elongated pad outlines, including rotated packages.
type Exit = (Point,Point,f64,f64);
#[derive(Default)]
struct Exits(HashMap<(i64,i64),Vec<Exit>>);
impl Exits {
    fn new(pads:&[PadInput],reach:f64,gap:f64,widths:&BTreeMap<i64,f64>)->Self {
        let mut out=Self::default();
        if reach<=0. { return out }
        let boxes:Vec<_>=pads.iter().filter(|p|p.3 && !p.2.is_empty() && !p.2[0].is_empty())
            .map(|p|(p,extent(p.2[0].iter().copied()))).collect();
        for &(p,_) in &boxes{
            let Some(&width)=widths.get(&p.0) else {continue};
            let c=p.1;
            let mut xx=0.;let mut xy=0.;let mut yy=0.;
            for w in p.2[0].windows(2){
                let a=midpoint(w[0],w[1]);
                let (x,y)=(a.0-c.0,a.1-c.1);
                xx+=x*x;xy+=x*y;yy+=y*y;
            }
            if (xx-yy).hypot(2.*xy)<=0.25*(xx+yy){continue}
            let ang=0.5*(2.*xy).atan2(xx-yy);
            let u=(ang.cos(),ang.sin());
            let half=p.2[0].iter().map(|q|((q.0-c.0)*u.0+(q.1-c.1)*u.1).abs()).fold(0.,f64::max);
            let band=gap+width/2.;
            if !boxes.iter().any(|(q,b)| q.0!=p.0 && box_distance_squared(c,*b)<band*band){continue}
            let len=half+reach;
            let span=len+band;
            for x in ((c.0-span)/4.).floor() as i64..=((c.0+span)/4.).floor() as i64{
                for y in ((c.1-span)/4.).floor() as i64..=((c.1+span)/4.).floor() as i64{
                    out.0.entry((x,y)).or_default().push((c,u,len,band));
                }
            }
        }
        out
    }
    fn pressure(&self,p:Point)->f64{
        let key=((p.0/4.).floor() as i64,(p.1/4.).floor() as i64);
        self.0.get(&key).into_iter().flatten().map(|&(c,u,len,b)|{
            let (x,y)=(p.0-c.0,p.1-c.1);
            let axial=(x*u.0+y*u.1).abs();
            let side=(x*u.1-y*u.0).abs();
            0.35*(1.-axial/len).max(0.)*(1.-side/b).max(0.)
        }).fold(0.,f64::max)
    }
}
#[test]
fn adjacent_pad_protects_axis_on_its_layer_only(){
 let mut pins=vec![(0,(0.,0.),vec![vec![(-1.,-0.1),(1.,-0.1),(1.,0.1),(-1.,0.1),(-1.,-0.1)]],true),
 (1,(0.,0.35),vec![vec![(-1.,0.25),(1.,0.45)]],true)];
 let w=BTreeMap::from([(0,0.5)]);
 let e=Exits::new(&pins,2.,0.2,&w);
 assert!(e.pressure((1.2,0.))>0.);
 assert_eq!(e.pressure((1.2,1.)),0.);
 pins[1].3=false;
 assert_eq!(Exits::new(&pins,2.,0.2,&w).pressure((1.2,0.)),0.);
}
