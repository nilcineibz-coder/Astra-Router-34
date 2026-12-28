//! Progressive footprints for local searches against a validated checkpoint.
use pyo3::prelude::*;

type Point = (f64, f64);
type Bounds = (f64, f64, f64, f64);

/// Build only the bounds. The caller opens one local map at a time and stops on
/// success. Long thin corridors may exceed the old square's side, but the area
/// budget keeps diagonal pairs from requesting a whole large board.
#[pyfunction]
pub fn adaptive_windows(
    a: Point,
    b: Point,
    outline_bounds: Bounds,
    padding: f64,
    span: f64,
    pitch: f64,
) -> Vec<Bounds> {
    let (left, bottom, right, top) = outline_bounds;
    let inside = |(x, y): Point| left <= x && x <= right && bottom <= y && y <= top;
    if ![left, bottom, right, top, padding, span, pitch]
        .iter()
        .all(|x| x.is_finite())
        || left >= right
        || bottom >= top
        || padding < 0.
        || span <= 0.
        || pitch <= 0.
        || !inside(a)
        || !inside(b)
    {
        return vec![];
    }

    let dx = (a.0 - b.0).abs();
    let dy = (a.1 - b.1).abs();
    let width = dx.max(dy);
    // Match the original FillSchedule::signal_windows on its whole domain.
    // Beyond that domain start at the normal clearance around the pair.
    let first = if width + 2. * padding <= span {
        (span / 6.).max(padding).min((span - width) / 2.)
    } else {
        padding.max(pitch)
    };
    // Reserve at least two additional tracks per side where possible. A
    // longer route needs more lateral room to bypass a blockage.
    let step = (2. * pitch).max(dx.hypot(dy) / 8.).min(span / 6.);
    let mut windows = Vec::with_capacity(3);
    for margin in [first, first + step, first + 3. * step] {
        let rect = (
            left.max(a.0.min(b.0) - margin),
            bottom.max(a.1.min(b.1) - margin),
            right.min(a.0.max(b.0) + margin),
            top.min(a.1.max(b.1) + margin),
        );
        // Normalized budgets follow the existing local span in board units.
        let x = (rect.2 - rect.0) / span;
        let y = (rect.3 - rect.1) / span;
        if x.max(y) > 6. || x * y > 4. {
            break;
        }
        if x > 0. && y > 0. && windows.last() != Some(&rect) {
            windows.push(rect);
        }
    }
    windows
}

#[cfg(test)]
mod tests {
    use super::*;

    const BOARD: Bounds = (-100., -100., 100., 100.);

    #[test]
    fn original_short_window_then_wider_margins_in_either_direction() {
        let a = (-3., -2.);
        let b = (3., 6.);
        let rows = adaptive_windows(a, b, BOARD, 2., 18., 0.25);
        assert_eq!(rows[0], (-6., -5., 6., 9.));
        assert_eq!(rows.len(), 3);
        assert_eq!(rows, adaptive_windows(b, a, BOARD, 2., 18., 0.25));
        for w in rows.windows(2) {
            let (r, s) = (w[0], w[1]);
            assert!(s.0 < r.0 && s.1 < r.1 && s.2 > r.2 && s.3 > r.3);
        }
        let coarse = adaptive_windows(a, b, BOARD, 2., 18., 1.);
        assert_eq!(coarse[0], rows[0]);
        assert!(coarse[1].2 > rows[1].2);
        let edge = adaptive_windows((0., 0.), (14., 0.), BOARD, 2., 18., 0.25);
        assert_eq!(edge[0], (-2., -2., 16., 2.));
    }

    #[test]
    fn accepts_long_thin_pairs_without_growing_unbounded_maps() {
        let rows = adaptive_windows((0., 0.), (70., 0.), BOARD, 2., 18., 0.5);
        assert_eq!(rows.len(), 2);
        assert!(rows[0].2 >= 70.);
        // Diagonal exceeds the area budget; the narrow one exceeds the axis budget.
        assert!(adaptive_windows((0., 0.), (60., 60.), BOARD, 2., 18., 0.5).is_empty());
        assert!(adaptive_windows((-90., 0.), (90., 0.), BOARD, 2., 18., 0.5).is_empty());
    }

    #[test]
    fn clips_to_the_outline_once_and_rejects_invalid_inputs() {
        let small = (-2., -3., 1., 2.);
        assert_eq!(
            adaptive_windows((0., 0.), (1., 2.), small, 2., 18., 0.5),
            vec![small]
        );
        let a = (0., 0.);
        for b in [(f64::NAN, 0.), (f64::INFINITY, 0.), (5., 1.)] {
            assert!(adaptive_windows(a, b, small, 2., 18., 0.5).is_empty());
        }
        for invalid in [0., -1., f64::INFINITY, f64::NAN] {
            assert!(adaptive_windows(a, a, BOARD, 2., invalid, 0.5).is_empty());
            assert!(adaptive_windows(a, a, BOARD, 2., 18., invalid).is_empty());
        }
    }
}
