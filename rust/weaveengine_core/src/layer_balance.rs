//! One bounded, reversible comparison before occupying a contested channel.
//! Prices for this trial never enter the global price history or the layer map.
use pyo3::prelude::*;
use std::collections::BTreeSet;

type Point = (f64, f64);
type Outline = (i64, usize, Py<PyAny>);
type Segment = (usize, Vec<Point>);

/// Gate prices are live estimates in mm from congestion::gate_pressures.
/// A contested last slot is worth 6 + 4 pitches. Use one present-congestion
/// cap as the opportunity cost of displacing an entire waiting trace. Cap
/// the sum so a finely triangulated corridor cannot earn unlimited credit.
#[pyfunction]
#[pyo3(signature = (prices, length, pitch, via, cap, local=false))]
fn balance_quote(
    prices: Vec<f64>,
    length: f64,
    pitch: f64,
    via: f64,
    cap: f64,
    local: bool,
) -> Option<(f64, f64)> {
    if ![length, pitch, via, cap]
        .iter()
        .all(|v| v.is_finite() && *v >= 0.)
        || pitch == 0.
        || length < 6. * pitch
        || prices.iter().any(|p| !p.is_finite() || *p < 0.)
    {
        return None;
    }
    let total = prices.iter().sum::<f64>();
    let peak = prices.into_iter().fold(0.0_f64, f64::max);
    // Ignore a few partially occupied gates. Repeated bottlenecks and the
    // last usable slot of another route are reasons to try another layer.
    if (local && peak + 1e-9 < 10. * pitch) || (peak < 5. * pitch && total < 10. * pitch) {
        return None;
    }
    let span = (length / (12. * pitch)).min(1.);
    let heat = (total / (10. * pitch)).min(1.) * span;
    let multiplier = 1. + (cap * heat / (10. * pitch)).min(2. * cap / total);
    Some((via * (1. - 0.8 * heat), multiplier))
}

/// An uninterrupted foreign plane cannot be a transit layer. A partial
/// pour is evaluated against the actual proposed path in balance_clear.
#[pyfunction]
fn balance_mask(
    py: Python<'_>,
    net: i64,
    origin: usize,
    pads: (Point, Point),
    pours: Vec<Outline>,
    margin: f64,
) -> PyResult<BTreeSet<usize>> {
    let mut skip = BTreeSet::new();
    if pours.is_empty() {
        return Ok(skip);
    }
    let chord = py
        .import("shapely")?
        .call_method1("LineString", (vec![pads.0, pads.1],))?
        .call_method1("buffer", (margin,))?;
    for (owner, layer, area) in pours {
        if owner != net
            && layer != origin
            && area
                .bind(py)
                .call_method1("covers", (&chord,))?
                .is_truthy()?
        {
            skip.insert(layer);
        }
    }
    Ok(skip)
}

/// Use the original pour contours, including holes, and the narrow bridges
/// found during fanout. Through vias affect *every* copper layer. Evaluate
/// their combined footprint; two cuts together may sever a narrow isthmus.
#[pyfunction]
#[pyo3(signature = (net, origin, segments, vias, radii, pours, bridges, active=None))]
fn balance_clear(
    py: Python<'_>,
    net: i64,
    origin: usize,
    segments: Vec<Segment>,
    vias: Vec<Point>,
    radii: (f64, f64),
    pours: Vec<Outline>,
    bridges: Vec<Outline>,
    active: Option<Vec<(i64, Point)>>,
) -> PyResult<bool> {
    if pours.is_empty() && bridges.is_empty() {
        return Ok(true);
    }
    let geo = py.import("shapely")?;
    let mut cuts = vec![];
    for (layer, points) in segments {
        if points.len() < 2 {
            return Ok(false);
        }
        let line = geo.call_method1("LineString", (points,))?;
        cuts.push((layer, line.call_method1("buffer", (radii.0,))?));
    }
    // Buffer the points as a set, with a small radius correction for the
    // inscribed polygon approximation of a circular clearance.
    let radius = radii.1 / (std::f64::consts::PI / 64.).cos();
    let disks = geo
        .call_method1("MultiPoint", (&vias,))?
        .call_method1("buffer", (radius,))?;
    // Read actual active sites each time (including after undo). Only a
    // connected chain of overlapping clearances can enlarge a new cut.
    let active = active.unwrap_or_default();
    for (owner, layer, bridge) in bridges {
        if owner == net {
            continue;
        }
        let shape = bridge.bind(py);
        if shape.call_method1("intersects", (&disks,))?.is_truthy()? {
            return Ok(false);
        }
        for (li, cut) in &cuts {
            if *li == layer && shape.call_method1("intersects", (cut,))?.is_truthy()? {
                return Ok(false);
            }
        }
    }
    for (owner, layer, area) in pours {
        if owner == net {
            continue;
        }
        let shape = area.bind(py);
        let mut taken = disks.clone();
        for (li, cut) in &cuts {
            if *li == layer && shape.call_method1("intersects", (cut,))?.is_truthy()? {
                // A transfer must not add longitudinal routing to a foreign
                // pour. Short accesses on the original layer may not split it.
                if layer != origin {
                    return Ok(false);
                }
                taken = taken.call_method1("union", (cut,))?;
            }
        }
        if !shape.call_method1("intersects", (&taken,))?.is_truthy()? {
            continue;
        }
        let mut nearby = Vec::new();
        let mut front = vias.clone();
        let mut available: Vec<_> = active
            .iter()
            .filter_map(|&(n, p)| (n != owner).then_some(p))
            .collect();
        while let Some(p) = front.pop() {
            available.retain(|&q| {
                if (p.0 - q.0).hypot(p.1 - q.1) <= 2. * radius {
                    nearby.push(q);
                    front.push(q);
                    false
                } else {
                    true
                }
            });
        }
        let before = if nearby.is_empty() {
            shape.clone()
        } else {
            let old = geo
                .call_method1("MultiPoint", (nearby,))?
                .call_method1("buffer", (radius,))?;
            shape.call_method1("difference", (old,))?
        };
        for part in geo.call_method1("get_parts", (before,))?.try_iter()? {
            let part = part?;
            if part.call_method1("intersects", (&taken,))?.is_truthy()? {
                let rest = part.call_method1("difference", (&taken,))?;
                if rest.getattr("is_empty")?.is_truthy()? || rest.hasattr("geoms")? {
                    return Ok(false);
                }
            }
        }
    }
    Ok(true)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(balance_quote, m)?)?;
    m.add_function(wrap_pyfunction!(balance_mask, m)?)?;
    m.add_function(wrap_pyfunction!(balance_clear, m)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cheap_short_or_quiet_routes_do_not_probe() {
        for prices in [vec![], vec![0.], vec![0.2, 0.4, 0.4], vec![f64::NAN]] {
            assert!(balance_quote(prices, 50., 0.4, 170., 100., false).is_none());
        }
        assert!(balance_quote(vec![5.], 1., 0.4, 170., 100., false).is_none());
        assert!(balance_quote(vec![3., 3.], 8., 0.4, 170., 100., true).is_none());
        assert!(balance_quote(vec![4.], 8., 0.4, 170., 100., true).is_some());
    }

    #[test]
    fn live_pressure_discounts_only_the_probe_and_caps_the_reward() {
        let quote = |prices| balance_quote(prices, 20., 0.4, 170., 100., false).unwrap();
        let low = quote(vec![2.]);
        let high = quote(vec![4.]);
        assert!(low.0 < 170. && high.0 < low.0 && high.0 >= 33.99);
        assert!(
            (high.0 * 2.
                - balance_quote(vec![4.], 20., 0.4, 340., 100., false)
                    .unwrap()
                    .0)
                .abs()
                < 1e-9
        );
        assert!((quote(vec![4.; 100]).1 - 1.) * 400. <= 200.01);
    }
}
