//! Editing constraints independent of the viewport. Locations in millimetres.
//! Pins are identified by their point, not the mutable index of a corner.
use pyo3::prelude::*;
use std::collections::BTreeSet;
type Pt = (f64, f64);
type Path = Vec<Pt>;
fn same(a: Pt, b: Pt) -> bool {
    (a.0 - b.0).abs() <= 1e-9 && (a.1 - b.1).abs() <= 1e-9
}

#[pyfunction]
pub fn manual_cut_many(points: Path, segments: Vec<usize>) -> PyResult<Vec<Path>> {
    let cuts: BTreeSet<usize> = segments.into_iter().collect();
    if cuts.is_empty() || cuts.iter().any(|&k| k >= points.len().saturating_sub(1)) {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "Seleção desatualizada",
        ));
    }
    let mut start = 0;
    let mut out = vec![];
    for k in cuts {
        if k > start {
            out.push(points[start..=k].to_vec())
        }
        start = k + 1;
    }
    if points.len() > start + 1 {
        out.push(points[start..].to_vec())
    }
    Ok(out)
}

// 0 movable, 1 operator pin, 2 immutable terminal/contact.
#[pyfunction]
pub fn manual_handles(points: Path, pins: Path, contacts: Vec<usize>) -> Vec<u8> {
    let fixed: BTreeSet<_> = contacts.into_iter().collect();
    points
        .iter()
        .enumerate()
        .map(|(i, &p)| {
            if i == 0 || i + 1 == points.len() || fixed.contains(&i) {
                2
            } else if pins.iter().any(|&v| same(p, v)) {
                1
            } else {
                0
            }
        })
        .collect()
}

/// Pinned vertices must still be present in the same order after a shove,
/// an insertion, a multi-drag, or an automatic local rebuild.
#[pyfunction]
pub fn manual_pinned(before: Path, after: Path, pins: Path) -> bool {
    if before.len() < 2
        || after.len() < 2
        || !same(before[0], after[0])
        || !same(*before.last().unwrap(), *after.last().unwrap())
    {
        return false;
    }
    let mut cursor = after.iter();
    let mut found = 0;
    for &pt in &before {
        if pins.iter().any(|&k| same(k, pt)) {
            if !cursor.any(|&p| same(p, pt)) {
                return false;
            }
            found += 1;
        }
    }
    found == pins.len()
}

/// A selected segment identifies exactly one fixed-to-fixed interval.
#[pyfunction]
pub fn manual_span(handles: Vec<u8>, segment: usize) -> Option<(usize, usize)> {
    if segment >= handles.len().saturating_sub(1) {
        return None;
    }
    let a = (0..=segment).rev().find(|&k| handles[k] != 0)?;
    let b = (segment + 1..handles.len()).find(|&k| handles[k] != 0)?;
    Some((a, b))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn line() -> Path {
        (0..8).map(|i| (i as f64, 0.)).collect()
    }
    #[test]
    fn adjacent_and_disjoint_cuts_never_bridge_or_leave_isolated_points() {
        let p = line();
        assert_eq!(
            manual_cut_many(p.clone(), vec![5, 1, 2, 1]).unwrap(),
            vec![p[..2].to_vec(), p[3..6].to_vec(), p[6..].to_vec()]
        );
        assert!(manual_cut_many(p, (0..7).collect()).unwrap().is_empty());
    }
    #[test]
    fn fixed_points_survive_index_shifts() {
        let p = line();
        let pins = vec![p[2], p[5]];
        let mut q = p.clone();
        q.insert(1, (0.5, 1.));
        assert!(manual_pinned(p.clone(), q.clone(), pins.clone()));
        q.remove(3);
        assert!(!manual_pinned(p.clone(), q, pins.clone()));
        let h = manual_handles(p, pins, vec![4]);
        assert_eq!(h, vec![2, 0, 1, 0, 2, 1, 0, 2]);
        assert_eq!(manual_span(h.clone(), 2), Some((2, 4)));
        assert_eq!(manual_span(h.clone(), 5), Some((5, 7)));
        assert_eq!(manual_span(h, 7), None);
    }
}
