//! Short pad escapes on an already routed board. No edits to the live map.
use pyo3::prelude::*;
type P = (f64, f64);
type Segment = (f64, Vec<P>);
fn d(a: P, b: P) -> f64 {
    (a.0 - b.0).hypot(a.1 - b.1)
}
fn paths(a: P, b: P) -> Vec<Vec<P>> {
    let (x, y) = (b.0 - a.0, b.1 - a.1);
    let m = x.abs().min(y.abs());
    if m < 1e-7 || (x.abs() - y.abs()).abs() < 1e-7 {
        return vec![vec![a, b]];
    }
    let (u, v) = (m * x.signum(), m * y.signum());
    let mid = (a.0 + (x - u) * 0.5, a.1 + (y - v) * 0.5);
    vec![
        vec![a, (b.0 - u, b.1 - v), b],
        vec![a, (a.0 + u, a.1 + v), b],
        vec![a, mid, (mid.0 + u, mid.1 + v), b],
    ]
}
fn length(p: &[P]) -> f64 {
    p.windows(2).map(|w| d(w[0], w[1])).sum()
}
fn split(p: &[P], mut at: f64) -> (Vec<P>, Vec<P>) {
    for (i, w) in p.windows(2).enumerate() {
        let l = d(w[0], w[1]);
        if at < l - 1e-6 {
            let t = at / l;
            let q = (
                w[0].0 + t * (w[1].0 - w[0].0),
                w[0].1 + t * (w[1].1 - w[0].1),
            );
            let mut a = p[..=i].to_vec();
            if at > 1e-6 {
                a.push(q)
            }
            let mut b = vec![*a.last().unwrap()];
            b.extend_from_slice(&p[i + 1..]);
            return (a, b);
        }
        at -= l;
    }
    (p.to_vec(), vec![])
}
fn sections(p: &[P], nom: f64, w: f64, r: f64) -> Vec<Segment> {
    if w >= nom || length(p) <= r {
        return vec![(w, p.to_vec())];
    }
    let (a, rest) = split(p, r);
    let mut out = vec![(w, a)];
    // Widen in two steps within the authorised length, never beyond it.
    let (a, b) = split(&out[0].1, r * 0.8);
    if b.len() > 1 {
        out[0].1 = a;
        out.push(((nom + w) / 2., b))
    }
    if rest.len() > 1 {
        out.push((nom, rest))
    }
    out
}
#[pyfunction]
pub fn access_route(
    a: P,
    targets: Vec<P>,
    nom: f64,
    floor: f64,
    reach: f64,
    fits: &Bound<'_, PyAny>,
) -> PyResult<Vec<Segment>> {
    let mut jobs = vec![];
    for b in targets {
        if d(a, b) < 0.02 || d(a, b) > 4. * reach {
            continue;
        }
        for p in paths(a, b) {
            let cost = length(&p) + nom * (p.len() - 2) as f64;
            jobs.push((cost, p))
        }
    }
    jobs.sort_by(|a, b| a.0.total_cmp(&b.0));
    let low = (floor * 1000. - 1e-8).ceil() / 1000.;
    for w in [nom, (nom + low) / 2., low] {
        if w > nom || w <= 0. {
            continue;
        }
        for (_, p) in jobs.iter().take(18) {
            for r in [reach * 0.5, reach] {
                let pieces = sections(p, nom, w, r);
                if fits.call1((&pieces,))?.is_truthy()? {
                    return Ok(pieces);
                }
                if w == nom || length(p) <= r {
                    break;
                }
            }
        }
        if low >= nom {
            break;
        }
    }
    Ok(vec![])
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn continuous_and_local() {
        for p in paths((0., 0.), (5., 2.)) {
            let s = sections(&p, 1., 0.35, 2.);
            assert!(s.windows(2).all(|w| w[0].1.last() == w[1].1.first()));
            assert_eq!(s.last().unwrap().0, 1.);
            assert!(
                (s.iter()
                    .filter(|x| x.0 < 1.)
                    .map(|x| length(&x.1))
                    .sum::<f64>()
                    - 2.)
                    .abs()
                    < 1e-6
            );
            assert!((s.iter().map(|x| length(&x.1)).sum::<f64>() - length(&p)).abs() < 1e-6)
        }
    }
}

// Map actual copper back to its verified electrical group. Project the
// terminal on each segment, including the interior of long straight runs.
fn projection(p: P, a: P, b: P) -> P {
    let v = (b.0 - a.0, b.1 - a.1);
    let t = (((p.0 - a.0) * v.0 + (p.1 - a.1) * v.1) / (v.0 * v.0 + v.1 * v.1).max(1e-20))
        .clamp(0., 1.);
    (a.0 + v.0 * t, a.1 + v.1 * t)
}
use std::collections::BTreeMap;
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn access_jobs(
    pads: Vec<(usize, usize, usize, P)>,
    tracks: Vec<(usize, Vec<P>)>,
    nom: f64,
    floor: f64,
    reach: f64,
    fits: &Bound<'_, PyAny>,
    commit: &Bound<'_, PyAny>,
) -> PyResult<()> {
    let mut parent = BTreeMap::new();
    let mut jobs = vec![];
    for &(id, g, n, a) in &pads {
        parent.insert(g, g);
        if n != 1 {
            continue;
        }
        let mut near: Vec<_> = pads
            .iter()
            .filter(|p| p.1 != g)
            .map(|p| (p.1, p.3))
            .collect();
        for (dst, path) in &tracks {
            if *dst == g {
                continue;
            }
            parent.insert(*dst, *dst);
            if let Some(q) = path
                .windows(2)
                .map(|w| projection(a, w[0], w[1]))
                .min_by(|&x, &y| d(a, x).total_cmp(&d(a, y)))
            {
                near.push((*dst, q))
            }
        }
        near.retain(|p| d(a, p.1) > 0.02 && d(a, p.1) <= 4. * reach);
        near.sort_by(|x, y| d(a, x.1).total_cmp(&d(a, y.1)).then(x.0.cmp(&y.0)));
        if !near.is_empty() {
            jobs.push((d(a, near[0].1), id, g, a, near))
        }
    }
    jobs.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
    for (_, id, g, a, mut near) in jobs {
        near.retain(|p| parent[&p.0] != parent[&g]);
        let bridge = access_route(
            a,
            near.iter().take(6).map(|p| p.1).collect(),
            nom,
            floor,
            reach,
            fits,
        )?;
        if let Some(last) = bridge.last().and_then(|s| s.1.last()) {
            let Some((dst, _)) = near.iter().find(|p| p.1 == *last) else {
                continue;
            };
            let (old, new) = (parent[&g], parent[dst]);
            commit.call1((id, &bridge))?;
            for v in parent.values_mut() {
                if *v == old {
                    *v = new
                }
            }
        }
    }
    Ok(())
}
#[test]
fn projection_hits_interior_or_endpoint() {
    assert_eq!(projection((2., 4.), (0., 0.), (6., 0.)), (2., 0.));
    assert_eq!(projection((9., 4.), (0., 0.), (6., 0.)), (6., 0.));
}
