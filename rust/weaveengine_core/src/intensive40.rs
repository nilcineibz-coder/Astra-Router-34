//! Bounded multi-source, multi-sink octilinear search. The raster is only a
//! proposal generator: the exact copper and the electrical witness are checked later.
use pyo3::{exceptions::PyValueError, prelude::*};
use std::{cmp::Reverse, collections::BinaryHeap};

type Pt = (f64, f64);
type Terminal = (f64, f64, f64);
type Proposal = (usize, usize, Vec<Pt>);
type Mask = Vec<Vec<Vec<Pt>>>;
const MAX_CELLS: usize = 800_000;

fn paint(mask: &mut [bool], nx: usize, ny: usize, shapes: Mask) {
    let mut xs = Vec::new();
    for rings in shapes {
        let (low, high) = rings
            .iter()
            .flatten()
            .fold((ny as f64, 0_f64), |(a, b), p| (a.min(p.1), b.max(p.1)));
        for row in low.ceil() as usize..=(high as usize).min(ny - 1) {
            let y = row as f64;
            xs.clear();
            for ring in &rings {
                for pair in ring.windows(2) {
                    let (a, b) = (pair[0], pair[1]);
                    if (a.1 > y) != (b.1 > y) {
                        xs.push(a.0 + (b.0 - a.0) * (y - a.1) / (b.1 - a.1));
                    }
                }
            }
            xs.sort_unstable_by(f64::total_cmp);
            for span in xs.chunks_exact(2) {
                if span[1] < 0. {
                    continue;
                }
                let l = span[0].ceil() as usize;
                let h = (span[1].floor() as usize).min(nx - 1);
                if l <= h {
                    mask[row * nx + l..=row * nx + h].fill(true);
                }
            }
        }
    }
}

fn run(
    nx: usize,
    ny: usize,
    shapes: Mask,
    from: Vec<Terminal>,
    to: Vec<Terminal>,
) -> Option<Proposal> {
    let size = nx * ny;
    let mut blocked = vec![false; size];
    paint(&mut blocked, nx, ny, shapes);
    let mut previous = vec![u32::MAX; size];
    let mut dist = vec![u64::MAX; size];
    let mut start = vec![u32::MAX; size];
    let mut target = vec![None; size];
    let mut heap = BinaryHeap::new();
    // Snap only at the end of a certified access. Exact connectors are
    // reinserted in the answer, including their sub-grid offsets.
    for (origin, rows) in [(true, &from), (false, &to)] {
        for (id, &(x, y, cost)) in rows.iter().enumerate() {
            if x < 0. || y < 0. || x >= nx as f64 || y >= ny as f64 {
                continue;
            }
            let (i, j) = (x.round() as isize, y.round() as isize);
            for q in j - 1..=j + 1 {
                for p in i - 1..=i + 1 {
                    if p < 0 || q < 0 || p >= nx as isize || q >= ny as isize {
                        continue;
                    }
                    let idx = q as usize * nx + p as usize;
                    if blocked[idx] {
                        continue;
                    }
                    let d = ((cost + (x - p as f64).hypot(y - q as f64)) * 1000.).round() as u64;
                    if origin && d < dist[idx] {
                        dist[idx] = d;
                        start[idx] = id as u32;
                        heap.push(Reverse((d, idx)));
                    } else if !origin && target[idx].is_none_or(|other| (d, id) < other) {
                        target[idx] = Some((d, id));
                    }
                }
            }
        }
    }
    let mut best = (u64::MAX, 0, 0);
    while let Some(Reverse((cost, idx))) = heap.pop() {
        if cost >= best.0 {
            break;
        }
        if cost != dist[idx] {
            continue;
        }
        if let Some((extra, dst)) = target[idx] {
            best = best.min((cost + extra, idx, dst));
        }
        let (i, j) = ((idx % nx) as isize, (idx / nx) as isize);
        for (dx, dy) in [
            (1, 0),
            (0, 1),
            (-1, 0),
            (0, -1),
            (1, 1),
            (1, -1),
            (-1, 1),
            (-1, -1),
        ] {
            let (p, q) = (i + dx, j + dy);
            if p < 0 || q < 0 || p >= nx as isize || q >= ny as isize {
                continue;
            }
            let next = q as usize * nx + p as usize;
            if blocked[next] {
                continue;
            }
            let diagonal = dx != 0 && dy != 0;
            if diagonal
                && (blocked[j as usize * nx + p as usize] || blocked[q as usize * nx + i as usize])
            {
                continue;
            }
            let bends = previous[idx] != u32::MAX
                && idx as isize - previous[idx] as isize != next as isize - idx as isize;
            let d = cost + if diagonal { 1414 } else { 1000 } + if bends { 480 } else { 0 };
            if d < dist[next] {
                dist[next] = d;
                previous[next] = idx as u32;
                start[next] = start[idx];
                heap.push(Reverse((d, next)));
            }
        }
    }
    if best.0 == u64::MAX {
        return None;
    }
    let (_, mut idx, dst) = best;
    let src = start[idx] as usize;
    let mut out = vec![(to[dst].0, to[dst].1)];
    let mut last = None;
    loop {
        let prev = previous[idx];
        let step = idx as i64 - prev as i64;
        if Some(step) != last {
            out.push(((idx % nx) as f64, (idx / nx) as f64));
        }
        if prev == u32::MAX {
            break;
        }
        last = Some(step);
        idx = prev as usize;
    }
    out.push((from[src].0, from[src].1));
    out.reverse();
    out.dedup();
    Some((src, dst, out))
}

#[pyfunction]
pub fn channel40(
    py: Python<'_>,
    nx: usize,
    ny: usize,
    shapes: Mask,
    from: Vec<Terminal>,
    to: Vec<Terminal>,
) -> PyResult<Option<Proposal>> {
    if nx == 0
        || ny == 0
        || nx.saturating_mul(ny) > MAX_CELLS
        || from.len() > 256
        || to.len() > 256
        || from
            .iter()
            .chain(&to)
            .any(|&(x, y, w)| !x.is_finite() || !y.is_finite() || !(0.0..1e8).contains(&w))
        || shapes
            .iter()
            .flatten()
            .flatten()
            .any(|&(x, y)| !(x.abs() < 1e10 && y.abs() < 1e10))
    {
        return Err(PyValueError::new_err(
            "Janela, coordenada ou custo fora do limite.",
        ));
    }
    Ok(py.allow_threads(move || run(nx, ny, shapes, from, to)))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn wall(h: f64) -> Mask {
        vec![vec![vec![
            (3.8, -1.),
            (5.1, -1.),
            (5.1, h),
            (3.8, h),
            (3.8, -1.),
        ]]]
    }
    #[test]
    fn detour_round_a_wall_and_block_when_closed() {
        let probe = |h| run(10, 10, wall(h), vec![(1., 1., 0.)], vec![(8., 1., 0.)]);
        assert!(probe(6.5).unwrap().2.iter().any(|p| p.1 > 6.5));
        assert!(probe(10.).is_none());
    }
    #[test]
    fn alternate_access_and_determinism() {
        let probe = || {
            run(
                10,
                10,
                wall(11.),
                vec![(1., 3., 0.), (7., 2., 3.)],
                vec![(8., 8., 0.)],
            )
            .unwrap()
        };
        assert_eq!(probe(), probe());
        assert_eq!(probe().0, 1);
    }
    #[test]
    fn ring_preserves_interiors() {
        let mut shape = wall(9.);
        shape[0].push(vec![(3.9, 3.), (3.9, 7.), (4.8, 7.), (4.8, 3.), (3.9, 3.)]);
        let mut mask = vec![false; 100];
        paint(&mut mask, 10, 10, shape);
        assert!(!mask[44] && mask[45]);
    }
}
