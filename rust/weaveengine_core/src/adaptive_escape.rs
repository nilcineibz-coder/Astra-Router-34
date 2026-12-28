//! Local EasyEDA fanout. The physical predicates are the inserter's existing
//! GEOS/DRC checks; the search and dimensional decisions live here.
use pyo3::prelude::*;
type P = (f64, f64);
type Escape = (f64, Vec<P>, Vec<P>);

/// Work on the µm grid used by the session exporter. A missing lower
/// bound never grants permission to narrow a class.
#[pyfunction]
pub fn escape_floor(nominal: f64, limits: Vec<Option<f64>>) -> f64 {
    if limits.is_empty() {
        return nominal;
    }
    limits
        .into_iter()
        .map(|x| x.filter(|v| v.is_finite() && *v > 0.).unwrap_or(nominal))
        .fold(0., f64::max)
}

fn widest<E>(
    lo: f64,
    hi: f64,
    mut ok: impl FnMut(f64) -> Result<bool, E>,
) -> Result<Option<f64>, E> {
    let mut a = (lo * 1000. - 1e-8).ceil() as i32;
    let mut b = (hi * 1000. + 1e-8).floor() as i32;
    if a > b || !ok(a as f64 / 1000.)? {
        return Ok(None);
    }
    while a < b {
        let m = a + (b - a + 1) / 2;
        if ok(m as f64 / 1000.)? {
            a = m;
        } else {
            b = m - 1;
        }
    }
    Ok(Some(a as f64 / 1000.))
}

fn dist(a: P, b: P) -> f64 {
    (a.0 - b.0).hypot(a.1 - b.1)
}
fn length(p: &[P]) -> f64 {
    p.windows(2).map(|w| dist(w[0], w[1])).sum()
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn adaptive_escape(
    rect: Vec<P>,
    minimum: f64,
    nominal: f64,
    reach: f64,
    radius: f64,
    gap: f64,
    step: f64,
    via: &Bound<'_, PyAny>,
    fits: &Bound<'_, PyAny>,
) -> PyResult<Vec<Escape>> {
    let mut out: Vec<Escape> = vec![];
    if rect.len() != 4
        || minimum <= 0.
        || nominal <= minimum
        || step <= 0.
        || reach <= radius + gap
        || reach > 10.
    {
        return Ok(out);
    }
    let center = ((rect[0].0 + rect[2].0) / 2., (rect[0].1 + rect[2].1) / 2.);
    let mut sides = [0, 1, 2, 3];
    sides.sort_by(|&i, &j| {
        dist(rect[i], rect[(i + 1) % 4]).total_cmp(&dist(rect[j], rect[(j + 1) % 4]))
    });
    let mut axes = vec![];
    for i in sides {
        let (a, b) = (rect[i], rect[(i + 1) % 4]);
        let edge = ((a.0 + b.0) / 2., (a.1 + b.1) / 2.);
        let len = dist(center, edge);
        if len < 1e-8 {
            continue;
        }
        let (dx, dy) = ((edge.0 - center.0) / len, (edge.1 - center.1) / len);
        let at =
            move |d: f64, side: f64| (edge.0 + dx * d - dy * side, edge.1 + dy * d + dx * side);
        // Keep a fixed overlap while increasing width so larger caps contain
        // smaller ones. The caller also checks actual overlap on nonrectangles.
        let overlap = (minimum * 0.15).max(0.025);
        for offset in [0., (minimum / 2. - overlap).max(0.)] {
            let start = at(offset, 0.);
            let end = at(offset + step.min(minimum / 2.), 0.);
            if fits
                .call1((vec![start, end], minimum, true))?
                .extract::<bool>()?
            {
                axes.push((at, start, dist(a, b).min(nominal), offset));
                break;
            }
        }
    }
    // Try both ends before adding bends. Only keep spatially distinct offers.
    for lateral in 0..=6 {
        for &(at, start, hi, offset) in &axes {
            for sign in [-1., 1.] {
                if lateral == 0 && sign > 0. {
                    continue;
                }
                let side = lateral as f64 * step * 3. * sign;
                for k in 0..=(reach / step).floor() as usize {
                    let d = k as f64 * step;
                    if d < radius + gap
                        || d - side.abs() < offset + minimum / 2.
                        || d.hypot(side) > reach
                    {
                        continue;
                    }
                    let site = at(d, side);
                    if out
                        .iter()
                        .any(|v| dist(*v.1.last().unwrap(), site) < radius)
                    {
                        continue;
                    }
                    let mut path = vec![start];
                    if lateral != 0 {
                        path.push(at(d - side.abs(), 0.));
                    }
                    path.push(site);
                    if length(&path) > reach || !via.call1(site)?.extract::<bool>()? {
                        continue;
                    }
                    let width = widest(minimum, hi, |w| {
                        fits.call1((&path, w, true))?.extract::<bool>()
                    })?;
                    if let Some(w) = width {
                        out.push((w, path, vec![]));
                        break;
                    }
                }
            }
        }
        if out.len() >= 4 {
            break;
        }
    }
    out.sort_by(|a, b| {
        b.0.total_cmp(&a.0)
            .then_with(|| length(&a.1).total_cmp(&length(&b.1)))
    });
    out.truncate(5);
    // Resume nominal copper at the earliest feasible point on the final leg.
    for (w, path, tail) in &mut out {
        if *w >= nominal {
            continue;
        }
        let end = path.pop().unwrap();
        let prev = *path.last().unwrap();
        let len = dist(prev, end);
        for k in 1..(len / step).ceil() as usize {
            let t = k as f64 * step / len;
            let mid = (prev.0 + (end.0 - prev.0) * t, prev.1 + (end.1 - prev.1) * t);
            if dist(mid, end) < nominal / 2. {
                break;
            }
            if fits
                .call1((vec![mid, end], nominal, false))?
                .extract::<bool>()?
            {
                tail.extend([mid, end]);
                break;
            }
        }
        path.push(tail.first().copied().unwrap_or(end));
    }
    Ok(out)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn bounds() {
        assert_eq!(escape_floor(0.5, vec![Some(0.2), Some(0.28)]), 0.28);
        assert_eq!(escape_floor(0.5, vec![None]), 0.5);
    }
    #[test]
    fn chooses_largest_legal() {
        assert_eq!(
            widest(0.2499995, 0.42, |w| Ok::<_, ()>(w <= 0.3134)).unwrap(),
            Some(0.313)
        );
        assert_eq!(
            widest(0.32, 0.42, |w| Ok::<_, ()>(w <= 0.31)).unwrap(),
            None
        );
    }
}
