#![deny(unsafe_code)]
use std::collections::HashMap;

use numpy::{
    IntoPyArray, PyArray1, PyReadonlyArray1, PyReadonlyArray2, PyReadwriteArray1,
    PyReadwriteArray2, PyReadwriteArray3,
};
use pyo3::{exceptions::PyValueError, prelude::*, types::PyDict};

mod shove29;
mod intensive40;
mod dynamic33;
mod guide33;
mod manual30;
mod control307;
mod edit307;
mod rebuild307;
mod reference307;
mod space30;
mod strict_copper;
mod buses28;
mod plan21;
mod collective20;
mod cascade;
mod frozen;
mod geometry;
mod grid;
mod layer_balance;
mod norm;
mod repulsion;
mod manager;
mod convergence;
mod taper_review;
mod regions;
mod sites;
mod site_paths;
mod terminals;
mod topology;

fn invalid(msg: &str) -> PyErr {
    PyValueError::new_err(msg.to_string())
}

/// IDs come exclusively from traversal order, independent of hash iteration.
#[pyfunction]
fn assemble<'py>(
    py: Python<'py>,
    tris: PyReadonlyArray2<'py, i32>,
    owners: HashMap<(i32, i32), i32>,
    vertices: usize,
) -> PyResult<Bound<'py, PyDict>> {
    let tris = tris.as_array();
    if tris.ncols() != 3 || tris.nrows() > i32::MAX as usize / 6 {
        return Err(invalid("triangle array exceeds map index range"));
    }
    let mut ids = HashMap::new();
    let mut ends = Vec::new();
    let mut incident = Vec::new();
    let mut edges = Vec::with_capacity(tris.len());
    for (t, tri) in tris.outer_iter().enumerate() {
        if tri.iter().any(|&v| v < 0 || v as usize >= vertices) {
            return Err(invalid("vertex outside triangle map"));
        }
        for k in 0..3 {
            let (a, b) = (tri[(k + 1) % 3], tri[(k + 2) % 3]);
            let key = (a.min(b), a.max(b));
            let id = *ids.entry(key).or_insert_with(|| {
                ends.extend([key.0, key.1]);
                incident.extend([t as i32, -1]);
                (incident.len() / 2 - 1) as i32
            });
            if incident[2 * id as usize] != t as i32 {
                incident[2 * id as usize + 1] = t as i32;
            }
            edges.push(id);
        }
    }
    let neighbors: Vec<_> = edges
        .iter()
        .enumerate()
        .map(|(i, &edge)| {
            let at = 2 * edge as usize;
            if incident[at] == (i / 3) as i32 {
                incident[at + 1]
            } else {
                incident[at]
            }
        })
        .collect();
    let mut kind = Vec::with_capacity(ends.len() / 2);
    let mut owner = Vec::with_capacity(ends.len() / 2);
    for (i, pair) in ends.chunks_exact(2).enumerate() {
        let border = incident[2 * i + 1] < 0;
        let pad = if border {
            *owners.get(&(pair[0], pair[1])).unwrap_or(&-1)
        } else {
            -1
        };
        owner.push(pad);
        kind.push(if !border {
            0
        } else if pad == -1 {
            1
        } else {
            2
        });
    }
    let out = PyDict::new(py);
    for (name, vec) in [
        ("tri_e", edges),
        ("tri_n", neighbors),
        ("edge_v", ends),
        ("edge_t", incident),
        ("edge_kind", kind),
        ("edge_owner", owner),
    ] {
        out.set_item(name, vec.into_pyarray(py))?;
    }
    Ok(out)
}

#[pyfunction]
fn capacity<'py>(
    py: Python<'py>,
    widths: PyReadonlyArray1<'py, f64>,
    kinds: PyReadonlyArray1<'py, i32>,
    pitch: f64,
) -> PyResult<Bound<'py, PyArray1<i32>>> {
    let widths = widths.as_slice()?;
    let kinds = kinds.as_slice()?;
    if widths.len() != kinds.len() || !pitch.is_finite() || pitch <= 0.0 {
        return Err(invalid("invalid pitch or widths"));
    }
    let mut caps = Vec::with_capacity(widths.len());
    for (&w, &k) in widths.iter().zip(kinds) {
        let n = if k == 1 {
            0.0
        } else {
            (w / pitch + 1e-9).floor() + 1.0
        };
        if !(0.0..=i32::MAX as f64).contains(&n) {
            return Err(invalid("capacity outside i32 range"));
        }
        caps.push(n as i32);
    }
    Ok(caps.into_pyarray(py))
}

type Step = (i32, i32, i32, i32, bool, bool, f64);
struct Mesh<'a> {
    triangles: &'a [i32],
    sides: &'a [i32],
    ends: &'a [i32],
    adjacent: &'a [i32],
    kind: &'a [i32],
    mids: &'a [f64],
    price: f64,
}
impl Mesh<'_> {
    fn visit(&self, h: usize, mut emit: impl FnMut(Step)) -> PyResult<()> {
        let e = h / 2;
        let &t = self
            .adjacent
            .get(h)
            .ok_or_else(|| invalid("half-edge outside map"))?;
        if t < 0 {
            return Ok(());
        }
        let base = 3 * t as usize;
        let sides = self
            .sides
            .get(base..base + 3)
            .ok_or_else(|| invalid("invalid triangle"))?;
        let entry = sides
            .iter()
            .position(|&x| x == e as i32)
            .ok_or_else(|| invalid("inconsistent incidence"))?;
        for (j, &b) in sides.iter().enumerate() {
            let i = b as usize;
            if j == entry || self.kind[i] == 1 {
                continue;
            }
            let k = 3 - entry - j;
            let corner = self.triangles[base + k];
            let next = if self.adjacent[2 * i + 1] < 0 {
                -1
            } else {
                2 * b + i32::from(self.adjacent[2 * i] == t)
            };
            let dx = self.mids[2 * i] - self.mids[2 * e];
            let dy = self.mids[2 * i + 1] - self.mids[2 * e + 1];
            emit((
                b,
                next,
                t,
                k as i32,
                corner == self.ends[2 * e],
                corner == self.ends[2 * i],
                norm::hypot(dx, dy) * self.price,
            ));
        }
        Ok(())
    }
}
type Arrays<'a> = (
    PyReadonlyArray2<'a, i32>,
    PyReadonlyArray2<'a, i32>,
    PyReadonlyArray2<'a, i32>,
    PyReadonlyArray2<'a, i32>,
    PyReadonlyArray1<'a, i32>,
    PyReadonlyArray2<'a, f64>,
);
fn mesh<'a>(arrays: &'a Arrays<'_>, price: f64) -> PyResult<Mesh<'a>> {
    Ok(Mesh {
        triangles: arrays.0.as_slice()?,
        sides: arrays.1.as_slice()?,
        ends: arrays.2.as_slice()?,
        adjacent: arrays.3.as_slice()?,
        kind: arrays.4.as_slice()?,
        mids: arrays.5.as_slice()?,
        price,
    })
}

#[pyfunction]
fn transitions(arrays: Arrays<'_>, price: f64, h: usize) -> PyResult<Vec<Step>> {
    let mut row = Vec::with_capacity(2);
    mesh(&arrays, price)?.visit(h, |step| row.push(step))?;
    Ok(row)
}
#[pyfunction]
fn update(
    arrays: Arrays<'_>,
    price: f64,
    subset: Option<PyReadonlyArray1<'_, i32>>,
    mut rows: PyReadwriteArray3<'_, i32>,
    mut lengths: PyReadwriteArray2<'_, f64>,
    mut counts: PyReadwriteArray1<'_, i32>,
) -> PyResult<()> {
    let mesh = mesh(&arrays, price)?;
    let rows = rows.as_slice_mut()?;
    let lengths = lengths.as_slice_mut()?;
    let counts = counts.as_slice_mut()?;
    if rows.len() < mesh.adjacent.len() * 12
        || lengths.len() < mesh.adjacent.len() * 2
        || counts.len() < mesh.adjacent.len()
    {
        return Err(invalid("transition buffer is too small"));
    }
    let mut fill = |h: usize| -> PyResult<()> {
        let mut j = 0;
        mesh.visit(h, |(b, next, t, k, u, v, len)| {
            let offset = (2 * h + j) * 6;
            rows[offset..offset + 6].copy_from_slice(&[b, next, t, k, u.into(), v.into()]);
            lengths[2 * h + j] = len;
            j += 1;
        })?;
        counts[h] = j as i32;
        Ok(())
    };
    if let Some(subset) = subset {
        for &h in subset.as_slice()? {
            fill(h as usize)?;
        }
    } else {
        for h in 0..mesh.adjacent.len() {
            fill(h)?;
        }
    }
    Ok(())
}
#[pymodule]
fn _core(module: &Bound<'_, PyModule>) -> PyResult<()> {
    space30::register(module)?;
    module.add_function(wrap_pyfunction!(intensive40::channel40, module)?)?;
    module.add_function(wrap_pyfunction!(regions::region_policy, module)?)?;
    module.add_function(wrap_pyfunction!(regions::region_width_ok, module)?)?;
    module.add_function(wrap_pyfunction!(taper_review::suspect_tapers, module)?)?;
    module.add_class::<manager::RecoveryManager>()?;
    module.add_class::<convergence::Negotiation18>()?;
    module.add_function(wrap_pyfunction!(convergence::marginal_excess,module)?)?;
    module.add_function(wrap_pyfunction!(convergence::carry_history,module)?)?;
    congestion::register(module)?;
    layer_balance::register(module)?;
    repulsion::register(module)?;
    recovery::register(module)?;
    negotiation::register(module)?;
    module.add_function(wrap_pyfunction!(cascade::recover_cascade, module)?)?;
    module.add_function(wrap_pyfunction!(plane_fanout::plane_fanout_search, module)?)?;
    module.add_function(wrap_pyfunction!(pricing::python_update_prices, module)?)?;
    module.add_function(wrap_pyfunction!(retirement::protected_parents, module)?)?;
    module.add_function(wrap_pyfunction!(dynamic33::pad_targets33, module)?)?;
    module.add_function(wrap_pyfunction!(dynamic33::pad_choice33, module)?)?;
    module.add_function(wrap_pyfunction!(guide33::guide33, module)?)?;
    module.add_function(wrap_pyfunction!(guide33::physical_tap33, module)?)?;
    module.add_class::<feedback34::Feedback34>()?;
    module.add_function(wrap_pyfunction!(local34::local34, module)?)?;
    module.add_function(wrap_pyfunction!(via34::via_trials34, module)?)?;
    module.add_function(wrap_pyfunction!(via34::via_accept34, module)?)?;
    module.add_function(wrap_pyfunction!(precision32::precision32, module)?)?;
    module.add_function(wrap_pyfunction!(precision32::nudge32, module)?)?;
    module.add_function(wrap_pyfunction!(precision32::accept_nudge32, module)?)?;
    module.add_function(wrap_pyfunction!(guide33::quality33, module)?)?;
    module.add_function(wrap_pyfunction!(guide33::escape_rings33, module)?)?;
    module.add_function(wrap_pyfunction!(retirement::risk33, module)?)?;
    module.add_function(wrap_pyfunction!(retirement::rescue_queue33, module)?)?;
    module.add_function(wrap_pyfunction!(retirement::rescue_accept33, module)?)?;
    module.add_function(wrap_pyfunction!(retirement::choose_retirements, module)?)?;
    module.add_function(wrap_pyfunction!(retirement::choose_overflow_evictions, module)?)?;
    plane_groups::register(module)?;
    module.add_function(wrap_pyfunction!(harmonic::harmonic_field, module)?)?;
    module.add_function(wrap_pyfunction!(access::access_jobs, module)?)?;
    module.add_function(wrap_pyfunction!(access::access_route, module)?)?;
    module.add_function(wrap_pyfunction!(adaptive_escape::escape_floor, module)?)?;
    module.add_function(wrap_pyfunction!(adaptive_escape::adaptive_escape, module)?)?;
    module.add_function(wrap_pyfunction!(fanout_assignment::choose_fanout, module)?)?;
    module.add_function(wrap_pyfunction!(plan21::rescue21, module)?)?;
    module.add_function(wrap_pyfunction!(shove29::shove29, module)?)?;
    module.add_class::<manual30::ManualOrigins>()?;
    module.add_function(wrap_pyfunction!(reference307::manual_references, module)?)?;
    module.add_function(wrap_pyfunction!(reference307::manual_pending, module)?)?;
    module.add_function(wrap_pyfunction!(edit307::edit307_candidates, module)?)?;
    module.add_function(wrap_pyfunction!(edit307::edit307_box, module)?)?;
    module.add_function(wrap_pyfunction!(edit307::edit307_insert, module)?)?;
    module.add_function(wrap_pyfunction!(edit307::edit307_remove, module)?)?;
    module.add_function(wrap_pyfunction!(edit307::edit307_snap, module)?)?;
    module.add_function(wrap_pyfunction!(rebuild307::manual_rebuild, module)?)?;
    module.add_function(wrap_pyfunction!(control307::manual_cut_many, module)?)?;
    module.add_function(wrap_pyfunction!(control307::manual_handles, module)?)?;
    module.add_function(wrap_pyfunction!(control307::manual_span, module)?)?;
    module.add_function(wrap_pyfunction!(control307::manual_pinned, module)?)?;
    module.add_function(wrap_pyfunction!(manual30::manual_path, module)?)?;
    module.add_function(wrap_pyfunction!(manual30::manual_nearest, module)?)?;
    module.add_function(wrap_pyfunction!(manual30::manual_split, module)?)?;
    module.add_function(wrap_pyfunction!(manual30::manual_push, module)?)?;
    module.add_function(wrap_pyfunction!(manual30::manual_drag, module)?)?;
    module.add_function(wrap_pyfunction!(manual30::manual_drill_ok, module)?)?;
    module.add_function(wrap_pyfunction!(strict_copper::copper_offsets, module)?)?;
    module.add_function(wrap_pyfunction!(buses28::plan28, module)?)?;
    module.add_function(wrap_pyfunction!(buses28::signature28, module)?)?;
    module.add_function(wrap_pyfunction!(buses28::retains28, module)?)?;
    module.add_function(wrap_pyfunction!(buses28::bus_audit28, module)?)?;
    module.add_function(wrap_pyfunction!(plan21::reserve21, module)?)?;
    module.add_function(wrap_pyfunction!(collective20::corridor_pairs, module)?)?;
    module.add_function(wrap_pyfunction!(collective20::merge_guides, module)?)?;
    module.add_function(wrap_pyfunction!(collective20::donor_order, module)?)?;
    module.add_function(wrap_pyfunction!(collective20::trunk_taps, module)?)?;
    module.add_function(wrap_pyfunction!(adaptive::adaptive_windows, module)?)?;
    module.add_function(wrap_pyfunction!(reconnect::reconnect_plan, module)?)?;
    module.add_function(wrap_pyfunction!(regional::regional_arrival_order, module)?)?;
    module.add_function(wrap_pyfunction!(regional::regional_retry_vias, module)?)?;
    module.add_function(wrap_pyfunction!(regional::regional_cut_limit, module)?)?;
    module.add_function(wrap_pyfunction!(regional::regional_window, module)?)?;
    module.add_function(wrap_pyfunction!(regional::congested_regions, module)?)?;
    module.add_function(wrap_pyfunction!(regional::regional_via_positions, module)?)?;
    module.add_function(wrap_pyfunction!(regional::regional_crossings, module)?)?;
    module.add_function(wrap_pyfunction!(regional::regional_cut_interval, module)?)?;
    module.add_function(wrap_pyfunction!(regional::regional_landing_points, module)?)?;
    module.add_class::<residual::ResidualFlow>()?;
    module.add_class::<incremental::Drawing>()?;
    module.add_function(wrap_pyfunction!(incremental::incremental_group, module)?)?;
    module.add_function(wrap_pyfunction!(incremental::incremental_choice, module)?)?;
    module.add_class::<fill::FillSchedule>()?;
    module.add_class::<workspace::SearchBuffers>()?;
    module.add_function(wrap_pyfunction!(regional::regional_exit_gates, module)?)?;
    module.add_function(wrap_pyfunction!(humanize::energy::geometry_advice, module)?)?;
    module.add_function(wrap_pyfunction!(humanize::budget25, module)?)?;
    module.add_function(wrap_pyfunction!(humanize::humanize, module)?)?;
    module.add_function(wrap_pyfunction!(assemble, module)?)?;
    module.add_function(wrap_pyfunction!(capacity, module)?)?;
    module.add_function(wrap_pyfunction!(transitions, module)?)?;
    module.add_function(wrap_pyfunction!(update, module)?)?;
    module.add_function(wrap_pyfunction!(terminals::terminals, module)?)?;
    module.add_function(wrap_pyfunction!(geometry::neighbors, module)?)?;
    module.add_function(wrap_pyfunction!(geometry::edge_geometry, module)?)?;
    module.add_function(wrap_pyfunction!(geometry::centres, module)?)?;
    module.add_function(wrap_pyfunction!(geometry::radius, module)?)?;
    module.add_function(wrap_pyfunction!(sites::write_triangle, module)?)?;
    module.add_function(wrap_pyfunction!(sites::write_edge, module)?)?;
    module.add_class::<frozen::FrozenMap>()?;
    module.add_class::<coordinate37::Coordinator37>()?;
    module.add_class::<management38::Management38>()?;
    module.add_class::<regional39::ConflictHistory39>()?;
    module.add_function(wrap_pyfunction!(surface39::surface_pairs39, module)?)?;
    module.add_function(wrap_pyfunction!(surface39::surface_paths39, module)?)?;
    module.add_function(wrap_pyfunction!(dependencies39::dependency_risk39, module)?)?;
    module.add_class::<grid::Grid>()?;
    module.add_class::<topology::Topology>()?;
    module.add_class::<topology::TopologyMark>()?;
    module.add_class::<topology::WireMark>()?;
    Ok(())
}

mod adaptive;
mod reconnect;
mod congestion;
mod recovery;
mod coordinate37;
mod management38;
mod regional39;
mod dependencies39;
mod surface39;
mod negotiation;
mod pricing;
mod plane_fanout;
mod feedback34;
mod local34;
mod via34;
mod precision32;
mod retirement;
mod humanize;
mod regional;
mod plane_groups;
mod residual;
mod incremental;
mod harmonic;
mod access;
mod adaptive_escape;
mod fanout_assignment;
mod fill;
mod workspace;



