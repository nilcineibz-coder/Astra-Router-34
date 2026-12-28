//! Assign physically checked plane fanouts without consuming all known exits of a signal pad.
use pyo3::{exceptions::PyValueError, prelude::*};

type PadOptions = (i64, bool, Vec<usize>);

struct Assignment<'a> {
    pads: &'a [PadOptions],
    owner: Vec<usize>,
    conflicts: Vec<Vec<usize>>,
    blocked: Vec<usize>,
    free: Vec<usize>,
}

impl Assignment<'_> {
    fn occupy(&mut self, choice: usize, put: bool) -> bool {
        let mut legal = true;
        for &other in &self.conflicts[choice] {
            let p = self.owner[other];
            if put {
                if self.blocked[other] == 0 {
                    self.free[p] -= 1;
                    if self.pads[p].1 && self.free[p] == 0 {
                        legal = false;
                    }
                }
                self.blocked[other] += 1;
            } else {
                self.blocked[other] -= 1;
                if self.blocked[other] == 0 {
                    self.free[p] += 1;
                }
            }
        }
        legal
    }

    fn greedy(&mut self, order: &[usize]) -> Vec<usize> {
        let mut choices = Vec::new();
        for &pad in order {
            // Prefer an alternative that leaves at least one option for each neighbour.
            let mut best = None;
            for &opt in &self.pads[pad].2 {
                if self.blocked[opt] != 0 {
                    continue;
                }
                let legal = self.occupy(opt, true);
                if legal {
                    let lost = self.conflicts[opt]
                        .iter()
                        .filter(|&&other| {
                            self.blocked[other] == 1 && self.free[self.owner[other]] == 0
                        })
                        .count();
                    if best.is_none_or(|(cost, _)| lost < cost) {
                        best = Some((lost, opt));
                    }
                }
                self.occupy(opt, false);
                if best.is_some_and(|(cost, _)| cost == 0) {
                    break;
                }
            }
            if let Some((_, opt)) = best {
                self.occupy(opt, true);
                choices.push(opt);
            }
        }
        for &opt in choices.iter().rev() {
            self.occupy(opt, false);
        }
        choices
    }

    fn improve(
        &mut self,
        order: &[usize],
        current: &mut Vec<usize>,
        best: &mut Vec<usize>,
        steps: &mut usize,
    ) {
        if current.len() > best.len() {
            best.clone_from(current);
        }
        if order.len() + current.len() <= best.len() || *steps == 0 {
            return;
        }
        *steps -= 1;
        let (&pad, rest) = order.split_first().unwrap();
        for &opt in &self.pads[pad].2 {
            if self.blocked[opt] != 0 {
                continue;
            }
            if self.occupy(opt, true) {
                current.push(opt);
                self.improve(rest, current, best, steps);
                current.pop();
            }
            self.occupy(opt, false);
            if best.len() == order.len() + current.len() || *steps == 0 {
                return;
            }
        }
        self.improve(rest, current, best, steps);
    }
}

#[pyfunction]
#[pyo3(signature=(pads, conflicts, sites=None))]
pub fn choose_fanout(
    mut pads: Vec<PadOptions>,
    conflicts: Vec<(usize, usize)>,
    sites: Option<Vec<usize>>,
) -> PyResult<Vec<usize>> {
    let size = pads.iter().map(|p| p.2.len()).sum();
    let mut owner = vec![usize::MAX; size];
    for (p, (_, _, options)) in pads.iter().enumerate() {
        for &opt in options {
            if opt >= size || owner[opt] != usize::MAX {
                return Err(PyValueError::new_err("Invalid fanout option id"));
            }
            owner[opt] = p;
        }
    }
    if let Some(sites) = sites {
        if sites.len() != size || sites.iter().any(|&id| id > size) {
            return Err(PyValueError::new_err("Invalid fanout physical site"));
        }
        let mut demand = vec![0usize; size + 1];
        for &site in &sites {
            demand[site] += 1;
        }
        // Existing copper and direct stubs first. For equivalent choices, use
        // the same hole for branches of the same net whenever they fit.
        for (_, _, options) in &mut pads {
            options.sort_by_key(|&i| (sites[i] != 0, std::cmp::Reverse(demand[sites[i]])));
        }
    }
    let mut adjacent = vec![Vec::new(); pads.len()];
    let mut edges = vec![Vec::new(); size];
    for (a, b) in conflicts {
        if a >= size || b >= size {
            return Err(PyValueError::new_err("Invalid fanout conflict"));
        }
        let (pa, pb) = (owner[a], owner[b]);
        if pa != pb && !(pads[pa].1 && pads[pb].1) {
            adjacent[pa].push(pb);
            adjacent[pb].push(pa);
            edges[a].push(b);
            edges[b].push(a);
        }
    }
    let mut solver = Assignment {
        pads: &pads,
        owner,
        conflicts: edges,
        blocked: vec![0; size],
        free: pads.iter().map(|p| p.2.len()).collect(),
    };
    let mut seen = vec![false; pads.len()];
    let mut selected = Vec::new();
    for start in 0..pads.len() {
        if seen[start] {
            continue;
        }
        let mut component = vec![start];
        seen[start] = true;
        let mut index = 0;
        while index < component.len() {
            for &p in &adjacent[component[index]] {
                if !seen[p] {
                    seen[p] = true;
                    component.push(p);
                }
            }
            index += 1;
        }
        let mut planes: Vec<_> = component.iter().copied().filter(|&p| !pads[p].1).collect();
        planes.sort_by_key(|&p| (pads[p].2.len(), pads[p].0));
        let mut best = solver.greedy(&planes);
        if best.len() < planes.len() && planes.len() <= 18 {
            let mut budget = 4096;
            solver.improve(&planes, &mut Vec::new(), &mut best, &mut budget);
        }
        for &opt in &best {
            solver.occupy(opt, true);
        }
        selected.extend(best);
        for p in component {
            if pads[p].1 {
                if let Some(&exit) = pads[p].2.iter().find(|&&opt| solver.blocked[opt] == 0) {
                    selected.push(exit);
                }
            }
        }
    }
    Ok(selected)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserves_a_signal_exit_and_relocates_the_flexible_plane() {
        let pads = vec![
            (10, false, vec![0, 1, 2]),
            (11, false, vec![3]),
            (12, true, vec![4, 5]),
        ];
        let edges = vec![(0, 3), (1, 4), (1, 5), (2, 4)];
        let mut solution = choose_fanout(pads.clone(), edges.clone(), None).unwrap();
        solution.sort_unstable();
        assert_eq!(solution, [2, 3, 5]);
        let mut reversed = choose_fanout(pads.into_iter().rev().collect(), edges, None).unwrap();
        reversed.sort_unstable();
        assert_eq!(solution, reversed);
    }
}
