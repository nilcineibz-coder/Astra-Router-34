//! Localize suspect tapers after the electrical partition changed.
//! The selector never certifies geometry. Each reduced set goes back to full DRC.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};
type Groups = BTreeMap<i64, Vec<Vec<i64>>>;
type Rect = (f64, f64, f64, f64);
type Stroke = (i64, usize, i64, usize, f64, (f64, f64), (f64, f64));
fn overlaps(a: Rect, b: Rect) -> bool {
    a.0 <= b.2 && a.2 >= b.0 && a.1 <= b.3 && a.3 >= b.1
}
fn normalize(parts: &[Vec<i64>]) -> BTreeSet<BTreeSet<i64>> {
    parts.iter().map(|p| p.iter().copied().collect()).collect()
}
#[pyfunction]
pub fn suspect_tapers(
    before: Groups,
    after: Groups,
    pads: BTreeMap<i64, Rect>,
    pours: Vec<(i64, usize)>,
    strokes: Vec<Stroke>,
    broad: bool,
) -> BTreeSet<(i64, usize)> {
    let mut changed = BTreeSet::new();
    let mut isolated = BTreeMap::<i64, Vec<Rect>>::new();
    for &net in before.keys().chain(after.keys()) {
        let old = normalize(before.get(&net).map_or(&[], Vec::as_slice));
        let new = normalize(after.get(&net).map_or(&[], Vec::as_slice));
        if old == new || !changed.insert(net) {
            continue;
        }
        for part in old.symmetric_difference(&new).filter(|g| g.len() == 1) {
            if let Some(&rect) = pads.get(part.first().unwrap()) {
                isolated.entry(net).or_default().push(rect);
            }
        }
    }
    let mut near = BTreeSet::new();
    let mut fallback = BTreeSet::new();
    for (wire, index, net, layer, width, (x, y), (u, v)) in strokes {
        let r = width / 2.;
        let rect = (x.min(u) - r, y.min(v) - r, x.max(u) + r, y.max(v) + r);
        let id = (wire, index);
        if changed.contains(&net) {
            fallback.insert(id);
            if isolated
                .get(&net)
                .is_some_and(|boxes| boxes.iter().any(|&b| overlaps(b, rect)))
            {
                near.insert(id);
            }
        }
        // A foreign taper on a pour layer can split a plane when refilled.
        if pours
            .iter()
            .any(|&(n, l)| l == layer && changed.contains(&n))
        {
            fallback.insert(id);
        }
    }
    if broad || near.is_empty() {
        fallback
    } else {
        near
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn preserve_other_wires_and_other_end() {
        let before = Groups::from([(1, vec![vec![1, 2], vec![3]])]);
        let after = Groups::from([(1, vec![vec![1, 2, 3]])]);
        let rect = (0., 0., 1., 1.);
        let strokes = vec![
            (7, 0, 1, 0, 0.2, (0., 0.), (1., 1.)),
            (7, 1, 1, 0, 0.2, (2., 2.), (3., 3.)),
            (8, 0, 2, 0, 0.2, (0., 0.), (1., 1.)),
        ];
        assert_eq!(
            suspect_tapers(
                before,
                after,
                BTreeMap::from([(3, rect)]),
                vec![],
                strokes,
                false
            ),
            BTreeSet::from([(7, 0)])
        );
    }
}
