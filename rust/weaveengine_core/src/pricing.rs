use pyo3::prelude::*;
use std::collections::BTreeMap;

const MAX_INCREMENT_MULTIPLIER: f64 = 64.0;
type Gate = (usize, usize);
// Portable value owned by the variant. The Python boundary serializes only
// numbers and pairs, never references to a native topology.
type PricingState = (f64, usize, u32, BTreeMap<Gate, u32>);
type PriceUpdate = (PricingState, Vec<(Gate, f64)>, bool);

#[pyfunction(name = "update_prices")]
pub fn python_update_prices(
    present: f64,
    growth: f64,
    limit: f64,
    initial_increment: f64,
    window: u32,
    gates: Vec<(Gate, u32)>,
    state: Option<PricingState>,
) -> PyResult<(f64, PriceUpdate)> {
    update_prices(
        present,
        growth,
        limit,
        initial_increment,
        window,
        gates,
        state,
    )
    .map_err(crate::invalid)
}
fn update_prices(
    present: f64,
    growth: f64,
    limit: f64,
    initial_increment: f64,
    window: u32,
    gates: Vec<(Gate, u32)>,
    state: Option<PricingState>,
) -> Result<(f64, PriceUpdate), &'static str> {
    if window == 0 || !limit.is_finite() || limit <= 0.0 {
        return Err("invalid adaptive pricing limits");
    }
    let (mut increment, best_count, mut unchanged, persistence) =
        state.unwrap_or((initial_increment, usize::MAX, 0, BTreeMap::new()));
    let count = gates.len();
    unchanged = if count > 0 && count >= best_count {
        unchanged.saturating_add(1)
    } else {
        0
    };
    let stagnant = unchanged >= window;
    if stagnant {
        increment = (increment * 2.0).min(MAX_INCREMENT_MULTIPLIER * initial_increment);
        unchanged = 0;
    }
    let mut next = BTreeMap::new();
    let mut history = Vec::with_capacity(count);
    for (key, excess) in gates {
        let streak = (persistence.get(&key).copied().unwrap_or(0) + 1).min(6);
        next.insert(key, streak);
        let delta = increment * f64::from(excess) * f64::from(1u32 << streak.saturating_sub(2));
        if !delta.is_finite() {
            return Err("history increment overflow");
        }
        history.push((key, delta));
    }
    let price = if count == 0 {
        present
    } else {
        (present * growth).min(limit)
    };
    Ok((
        price,
        ((increment, best_count.min(count), unchanged, next), history, stagnant),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn alternating_counts_reach_window_and_stop_at_cap() {
        let mut state = None;
        for round in 0..100 {
            let gates = (0..152 + round % 2).map(|edge| ((0, edge), 1)).collect();
            let (_, (next, _, stagnant)) = update_prices(1., 1., 2., 0.5, 2, gates, state).unwrap();
            assert_eq!(next.1, 152);
            assert_eq!(stagnant, round > 0 && round % 2 == 0);
            assert!(next.0 <= 32.);
            state = Some(next);
        }
        assert_eq!(state.unwrap().0, 32.);
    }
    #[test]
    fn persistence_and_resume() {
        let mut state = None;
        let mut price = 127.;
        for expected in [1., 1., 2., 8., 16., 32., 64.] {
            let (raised, (saved, history, stagnant)) =
                update_prices(price, 1.5, 6350., 1., 3, vec![((0, 3), 1)], state).unwrap();
            assert!(raised > price);
            assert_eq!(history[0].1, expected);
            assert_eq!(stagnant, expected == 8. || expected == 64.);
            assert_eq!(saved.1, 1);
            price = raised;
            state = Some(saved);
        }
        let (same, (saved, _, _)) = update_prices(price, 1.5, 6350., 1., 3, vec![], state).unwrap();
        assert_eq!(same, price);
        let (limit, (_, history, _)) =
            update_prices(6000., 1.5, 6350., 1., 3, vec![((0, 3), 2)], Some(saved)).unwrap();
        assert_eq!(limit, 6350.);
        assert_eq!(history[0].1, 8.);
    }
}
