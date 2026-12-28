//! Splices induced by via edits. Refusals are decided before changing any path.
use std::cmp::Reverse;
use std::collections::{HashMap, HashSet};
use std::sync::Arc;

pub(crate) type Step = (i32, i32, i32, i32);
pub(crate) type Wire = i64;
pub(crate) type Path = (u64, Arc<Vec<Step>>);
type Paths = HashMap<Wire, Path>;

pub(crate) struct Edit {
    wire: Wire,
    start: usize,
    end: usize,
    replacement: Vec<Step>,
}

impl Edit {
    fn new(wire: Wire, start: usize, end: usize, replacement: Vec<Step>) -> Self {
        Self {
            wire,
            start,
            end,
            replacement,
        }
    }
}

pub(crate) fn apply(paths: &mut Paths, mut edits: Vec<Edit>) {
    edits.sort_unstable_by_key(|edit| (edit.wire, Reverse(edit.start)));
    for edit in edits {
        let path = &mut paths.get_mut(&edit.wire).unwrap().1;
        Arc::make_mut(path).splice(edit.start..edit.end, edit.replacement);
    }
}

pub(crate) fn carry(
    paths: &Paths,
    tri: i32,
    outer: [i32; 3],
    spokes: [i32; 6],
    big: [i32; 3],
    small: [i32; 3],
    nested: &[Vec<Wire>; 3],
) -> Option<Vec<Edit>> {
    let mut edits = Vec::new();
    let mut touched = HashSet::new();
    for (i, group) in nested.iter().enumerate() {
        let k = (i + 2) % 3;
        let [first, second] = [spokes[2 * i], spokes[2 * i + 1]];
        for (pos, &wire) in group.iter().enumerate() {
            if !touched.insert(wire) {
                return None;
            }
            let steps = &paths.get(&wire)?.1;
            let m = steps.iter().position(|step| step.1 == tri)?;
            let (leave, _, _, slot) = steps[m];
            let pos = i32::try_from(pos).ok()?;
            let replacement = if leave == outer[k] {
                vec![
                    (first, big[k], 1, pos),
                    (second, small[i], 0, pos),
                    (leave, big[i], 0, slot),
                ]
            } else {
                vec![
                    (second, big[i], 0, pos),
                    (first, small[i], 0, pos),
                    (leave, big[k], 1, slot),
                ]
            };
            edits.push(Edit::new(wire, m, m + 1, replacement));
        }
    }
    Some(edits)
}

// Distinct edges of one triangle meet at the vertex opposite the third edge.
fn corner(edges: &[i32; 3], a: i32, b: i32) -> Option<i32> {
    let i = edges.iter().position(|&e| e == a)?;
    let j = edges.iter().position(|&e| e == b)?;
    (i != j).then_some(3 - i as i32 - j as i32)
}

pub(crate) fn flip(
    paths: &Paths,
    wires: &[Wire],
    diagonal: i32,
    t1: i32,
    t2: i32,
    [bp, qb, pd, dq]: [i32; 4],
    row: &[Wire],
) -> Option<Vec<Edit>> {
    let home = |edge| match edge {
        e if e == bp || e == pd => Some((t1, [pd, diagonal, bp])),
        e if e == qb || e == dq => Some((t2, [dq, qb, diagonal])),
        _ => None,
    };
    let slots: HashMap<_, _> = row
        .iter()
        .enumerate()
        .map(|(pos, &wire)| (wire, pos as i32))
        .collect();
    if slots.len() != row.len() {
        return None;
    }
    let in_quad = |tri| tri == t1 || tri == t2;
    let mut edits = Vec::new();
    for &wire in wires {
        let steps = &paths.get(&wire)?.1;
        let mut m = 0;
        while m < steps.len() {
            if !in_quad(steps[m].1) {
                m += 1;
                continue;
            }
            let start = m;
            let came = steps.get(m.checked_sub(1)?)?.0;
            let (ta, a) = home(came)?;
            while m + 1 < steps.len() && in_quad(steps[m + 1].1) && steps[m].0 == diagonal {
                m += 1;
            }
            let (leave, _, _, slot) = steps[m];
            let (tb, b) = home(leave)?;
            let replacement = if ta == tb {
                vec![(leave, ta, corner(&a, came, leave)?, slot)]
            } else {
                vec![
                    (
                        diagonal,
                        ta,
                        corner(&a, came, diagonal)?,
                        *slots.get(&wire)?,
                    ),
                    (leave, tb, corner(&b, diagonal, leave)?, slot),
                ]
            };
            edits.push(Edit::new(wire, start, m + 1, replacement));
            m += 1;
        }
    }
    Some(edits)
}

struct Run {
    wire: Wire,
    start: usize,
    end: usize,
    came: i32,
    leave: i32,
    slot: i32,
}

type Fill = (Vec<Edit>, HashMap<i32, Vec<Wire>>, HashMap<i32, [i32; 3]>);

pub(crate) fn delete(
    paths: &Paths,
    gates: &HashMap<usize, Vec<Wire>>,
    wires: &[Wire],
    removed: &[i32],
    ring: &[(i32, bool)],
    diagonals: &[(usize, usize, i32, bool)],
    triangles: &[(i32, [i32; 3])],
) -> Option<Fill> {
    let removed: HashSet<_> = removed.iter().copied().collect();
    let at: HashMap<_, _> = ring.iter().enumerate().map(|(i, &(e, _))| (e, i)).collect();
    let mut runs = Vec::new();
    for &wire in wires {
        let steps = &paths.get(&wire)?.1;
        let mut m = 0;
        while m < steps.len() {
            if !removed.contains(&steps[m].1) {
                m += 1;
                continue;
            }
            let start = m;
            while m + 1 < steps.len() && removed.contains(&steps[m + 1].1) {
                m += 1;
            }
            let came = steps.get(start.checked_sub(1)?)?.0;
            let (leave, _, _, slot) = steps[m];
            runs.push(Run {
                wire,
                start,
                end: m + 1,
                came,
                leave,
                slot,
            });
            m += 1;
        }
    }
    let mut rows = HashMap::new();
    let mut slots = HashMap::new();
    let mut cuts = HashMap::new();
    for &(i, j, edge, forward) in diagonals {
        cuts.insert(edge, (i, j));
        let mut crossing = Vec::new();
        for run in &runs {
            let a = *at.get(&run.came)?;
            let b = *at.get(&run.leave)?;
            let inside = |edge| i <= edge && edge < j;
            if inside(a) == inside(b) {
                continue;
            }
            let end = if inside(a) { a } else { b };
            let (gate, oriented) = ring[end];
            let row = gates.get(&(gate as usize))?;
            let rank = row.iter().position(|&w| w == run.wire)?;
            let along = if oriented { rank } else { row.len() - 1 - rank };
            crossing.push((end - i, along, run.wire));
        }
        crossing.sort_by_key(|&(end, along, _)| (end, along));
        if !forward {
            crossing.reverse();
        }
        let row: Vec<_> = crossing.into_iter().map(|(_, _, w)| w).collect();
        let positions: HashMap<_, _> = row
            .iter()
            .enumerate()
            .map(|(i, &w)| (w, i as i32))
            .collect();
        if positions.len() != row.len() {
            return None;
        }
        rows.insert(edge, row);
        slots.insert(edge, positions);
    }
    let faces: HashMap<_, _> = triangles.iter().copied().collect();
    let mut home: HashMap<i32, Vec<i32>> = HashMap::new();
    let mut counts = HashMap::new();
    for &(tri, edges) in triangles {
        counts.insert(tri, [0; 3]);
        for e in edges {
            home.entry(e).or_default().push(tri);
        }
    }
    let mut edits = Vec::with_capacity(runs.len());
    for run in runs {
        let a = *at.get(&run.came)?;
        let b = *at.get(&run.leave)?;
        let mut tri = *home.get(&run.came)?.first()?;
        let mut prev = run.came;
        let mut replacement = Vec::new();
        loop {
            let edges = faces.get(&tri)?;
            if edges.contains(&run.leave) {
                let k = corner(edges, prev, run.leave)?;
                replacement.push((run.leave, tri, k, run.slot));
                counts.get_mut(&tri)?[k as usize] += 1;
                break;
            }
            if replacement.len() >= triangles.len() {
                return None;
            }
            let (next, slot) = edges.iter().filter(|&&e| e != prev).find_map(|&edge| {
                let &(i, j) = cuts.get(&edge)?;
                ((i <= a && a < j) != (i <= b && b < j))
                    .then(|| slots.get(&edge)?.get(&run.wire).map(|&slot| (edge, slot)))?
            })?;
            let k = corner(edges, prev, next)?;
            replacement.push((next, tri, k, slot));
            counts.get_mut(&tri)?[k as usize] += 1;
            tri = *home.get(&next)?.iter().find(|&&t| t != tri)?;
            prev = next;
        }
        edits.push(Edit::new(run.wire, run.start, run.end, replacement));
    }
    Some((edits, rows, counts))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splices_preserve_indices_and_the_shared_undo_version() {
        let original = Arc::new(vec![
            (1, -1, -1, 0),
            (2, 10, 0, 2),
            (3, 11, 1, 4),
            (4, 12, 2, 7),
        ]);
        let mut paths = HashMap::from([(5, (0, original.clone()))]);
        let edits = vec![
            Edit::new(5, 1, 2, vec![(8, 20, 0, 1), (9, 21, 2, 2)]),
            Edit::new(5, 3, 4, vec![(7, 30, 1, 7)]),
        ];
        apply(&mut paths, edits);
        assert_eq!(
            &paths[&5].1[..],
            &[
                (1, -1, -1, 0),
                (8, 20, 0, 1),
                (9, 21, 2, 2),
                (3, 11, 1, 4),
                (7, 30, 1, 7)
            ]
        );
        assert_eq!(original.len(), 4);
        paths.get_mut(&5).unwrap().1 = original.clone();
        assert!(Arc::ptr_eq(&paths[&5].1, &original));
    }

    #[test]
    fn flip_with_a_terminal_inside_refuses_before_any_splice() {
        let original = Arc::new(vec![(20, 1, 0, 0), (21, 2, 1, 0)]);
        let paths = HashMap::from([(5, (0, original.clone()))]);
        assert!(flip(&paths, &[5], 20, 1, 2, [11, 12, 13, 14], &[5]).is_none());
        assert!(Arc::ptr_eq(&paths[&5].1, &original));
    }
}
