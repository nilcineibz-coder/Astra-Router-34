//! Electrical access to the two *verified* components of a broken connection.
//! Geometry comes from a single-net connectivity pass over the current frozen
//! candidate, never from the old MST, a removed via or a pour outline.
use super::XY;
use pyo3::PyResult;

// Representative pad of the component, legal layer, kind, terminal ID, path.
// Kinds: pad, generated via, trace centreline, fixed copper edge, fixed via.
pub(super) type Contact = (i64, usize, u8, i64, Vec<XY>);
type Landing = (usize, u8, i64, XY);
pub(super) type Bridge = (Landing, Landing);
const LIMIT: usize = 6;

#[derive(Clone, Copy)]
struct Segment {
    layer: usize,
    kind: u8,
    id: i64,
    a: XY,
    b: XY,
}

impl Segment {
    fn landing(self, p: XY) -> Landing {
        (self.layer, self.kind, self.id, p)
    }

    fn project(self, p: XY) -> XY {
        let (dx, dy) = (self.b.0 - self.a.0, self.b.1 - self.a.1);
        let d2 = dx * dx + dy * dy;
        if d2 == 0. {
            return self.a;
        }
        let t = (((p.0 - self.a.0) * dx + (p.1 - self.a.1) * dy) / d2).clamp(0., 1.);
        (self.a.0 + t * dx, self.a.1 + t * dy)
    }

    fn samples(self) -> impl Iterator<Item = XY> {
        // An interior point also allows parallel trunks to be joined when
        // both end projections fall inside pads or blocked corners.
        let mid = ((self.a.0 + self.b.0) / 2., (self.a.1 + self.b.1) / 2.);
        [self.a, self.b, mid]
            .into_iter()
            .take(if self.a == self.b { 1 } else { 3 })
    }
}

fn distance(a: XY, b: XY) -> f64 {
    (a.0 - b.0).hypot(a.1 - b.1)
}

// Keep one representative per local landing pair. Do not fill all slots
// with tiny consecutive tessellation edges of the same fixed trace.
fn insert(best: &mut Vec<(f64, Bridge)>, score: f64, pair: Bridge, pitch: f64) {
    let (a, b) = pair;
    if let Some(i) = best.iter().position(|(_, (x, y))| {
        a.0 == x.0 && b.0 == y.0 && distance(a.3, x.3) < pitch && distance(b.3, y.3) < pitch
    }) {
        if best[i].0 <= score {
            return;
        }
        best.remove(i);
    }
    let i = best.partition_point(|(s, _)| *s <= score);
    if i < LIMIT {
        best.insert(i, (score, pair));
        best.truncate(LIMIT);
    }
}

pub(super) fn rank(
    groups: (i64, i64),
    original: (i64, i64),
    mut contacts: Vec<Contact>,
    pitch: f64,
    span: f64,
    vias: bool,
    mut check: impl FnMut() -> PyResult<()>,
) -> PyResult<Vec<Bridge>> {
    if groups.0 == groups.1 || !(pitch > 0. && span > 0.) {
        return Ok(vec![]);
    }
    let (mut left, mut right) = (vec![], vec![]);
    contacts.sort_by_key(|c| (c.0, c.1, c.2, c.3));
    for (owner, layer, kind, id, path) in contacts {
        let side = if owner == groups.0 {
            &mut left
        } else if owner == groups.1 {
            &mut right
        } else {
            continue;
        };
        if kind > 4 || path.is_empty() || path.iter().any(|p| !p.0.is_finite() || !p.1.is_finite())
        {
            continue;
        }
        for i in 0..path.len().saturating_sub(1).max(1) {
            side.push(Segment {
                layer,
                kind,
                id,
                a: path[i],
                b: path[(i + 1).min(path.len() - 1)],
            });
        }
    }
    let mut best = Vec::with_capacity(LIMIT + 1);
    let mut pairs = 0;
    // Memory is linear in the two real components, not in the number of
    // possible bridges. Poll even on rejected pairs (large polygon contours).
    right.sort_by(|a, b| a.a.0.min(a.b.0).total_cmp(&b.a.0.min(b.b.0)));
    for a in left {
        for &b in &right {
            if b.a.0.min(b.b.0) > a.a.0.max(a.b.0) + span {
                break;
            }
            pairs += 1usize;
            if pairs % 512 == 0 {
                check()?;
            }
            if b.a.0.max(b.b.0) < a.a.0.min(a.b.0) - span
                || b.a.1.max(b.b.1) < a.a.1.min(a.b.1) - span
                || b.a.1.min(b.b.1) > a.a.1.max(a.b.1) + span
                || (!vias && a.layer != b.layer)
                || (a.kind == 0 && b.kind == 0 && (a.id, b.id) == original)
            {
                continue;
            }
            let mut consider = |x: XY, y: XY| {
                let d = distance(x, y);
                if d < 1e-7 || (x.0 - y.0).abs().max((x.1 - y.1).abs()) > span {
                    return;
                }
                // These are *ranking* terms only. Regional search still has
                // to realize the connection with actual widths and vias.
                let turns = if a.layer == b.layer { 0. } else { 6. * pitch };
                let taps = [a.kind, b.kind]
                    .iter()
                    .filter(|&&k| k == 2 || k == 3)
                    .count();
                let score = d + turns + 0.25 * taps as f64 * pitch;
                insert(&mut best, score, (a.landing(x), b.landing(y)), pitch);
            };
            for p in a.samples() {
                consider(p, b.project(p));
            }
            for p in b.samples() {
                consider(a.project(p), p);
            }
        }
    }
    Ok(best.into_iter().map(|(_, p)| p).collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ranked(rows: Vec<Contact>) -> Vec<Bridge> {
        rank((1, 2), (1, 2), rows, 0.4, 19., false, || Ok(())).unwrap()
    }

    #[test]
    fn bridges_two_trunks_with_remote_pads_without_tapping_a_third_group() {
        let items = ranked(vec![
            (1, 0, 2, 0, vec![(0., 0.), (100., 0.)]),
            (2, 0, 3, 0, vec![(44., 2.), (44., 12.)]),
            (3, 0, 1, 8, vec![(44., 1.)]),
        ]);
        assert_eq!(items[0], ((0, 2, 0, (44., 0.)), (0, 3, 0, (44., 2.))));
        assert!(items.len() > 1 && items.len() <= LIMIT);
    }

    #[test]
    fn refuses_layer_shortcuts_and_prefers_a_proven_existing_via() {
        let mut rows = vec![
            (1, 0, 0, 1, vec![(2., 3.)]),
            (2, 1, 2, 0, vec![(2., 4.), (9., 4.)]),
        ];
        assert!(ranked(rows.clone()).is_empty());
        rows.push((2, 0, 1, 77, vec![(2., 4.)]));
        assert_eq!(ranked(rows.clone())[0].1, (0, 1, 77, (2., 4.)));
        assert!(rank((1, 1), (1, 2), rows, 0.4, 19., true, || Ok(()))
            .unwrap()
            .is_empty());
    }
}
