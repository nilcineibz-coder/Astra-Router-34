//! Opportunity cost of consuming a contested passage, in equivalent mm of track.
use pyo3::prelude::*;

// Gate, capacity and occupied load (in base trace widths), foreign nominal
// demand, foreign airwire demand, width needed by an isolated pad, price history.
type Gate = (usize, f64, f64, f64, f64, f64, f64);
const EPS: f64 = 1e-9;


#[pyfunction]
fn gate_pressures(rows: Vec<Gate>, weight: f64, pitch: f64) -> Vec<(usize, f64)> {
    prices_for(rows, weight, pitch, false)
}

#[pyfunction]
fn balance_gate_pressures(rows: Vec<Gate>, weight: f64, pitch: f64) -> Vec<(usize, f64)> {
    prices_for(rows, weight, pitch, true)
}

fn prices_for(rows: Vec<Gate>, weight: f64, pitch: f64, balance: bool) -> Vec<(usize, f64)> {
    let mut prices = Vec::new();
    for (gate, capacity, load, nominal, aerial, exit_width, history) in rows {
        let before = (capacity - load).max(0.0);
        let after = (before - weight).max(0.0);
        // Two estimates of the competing wires. Using their maximum avoids
        // counting a wire twice when its airwire and nominal route agree.
        let demand = nominal.max(aerial).max(0.0);
        let displaced = (demand.min(before) - demand.min(after)) / weight;
        // Losing the last complete base-width slot blocks an ordinary trace
        // even when part of that width remains. A multi-layer rival only
        // contributes its fractional demand on this layer.
        let last_slot = if before + EPS >= 1.0 && after + EPS < 1.0 {
            demand.min(1.0)
        } else {
            0.0
        };
        let occupancy = if load > EPS && capacity > EPS {
            (1.0 - after / weight).clamp(0.0, 1.0) * (load / capacity).min(1.0)
        } else {
            0.0
        };
        let exit_lost = exit_width > EPS && before + EPS >= exit_width && after + EPS < exit_width;
        let pressure = 6.0 * displaced + 4.0 * last_slot + 2.0 * occupancy
            + if exit_lost { 12.0 } else { 0.0 };
        // In a layer comparison the competing connection may already have
        // been committed and removed from the demand table. Displacing it
        // still costs at least the loss of one complete slot.
        let pressure = if balance && load > EPS && before + EPS < weight {
            pressure.max(10.0)
        } else {
            pressure
        };
        // The A* already bills history; it only amplifies *current* contention here.
        let recurring = 1.0 + 0.5 * (history / pitch).clamp(0.0, 1.0);
        let price = pitch * (pressure * recurring).min(16.0);
        if price > EPS {
            prices.push((gate, price));
        }
    }
    prices
}

/// Cost and pressure must be measured on both complete paths in the same
/// state, excluding the temporary A* penalties used to discover alternatives.
#[pyfunction]
fn accept_pressure_detour(
    base_cost: f64, alt_cost: f64, base_length: f64, alt_length: f64,
    base_pressure: f64, alt_pressure: f64,
) -> bool {
    let values = [base_cost, alt_cost, base_length, alt_length, base_pressure, alt_pressure];
    if values.iter().any(|v| !v.is_finite() || *v < 0.0) {
        return false;
    }
    // Compare sums by differences to avoid overflow. Ties keep the incumbent.
    alt_cost - base_cost < base_pressure - alt_pressure
}

#[pyfunction]
fn accept_extra_detour(base_cost: f64, alt_cost: f64, base_length: f64, alt_length: f64,
                       base_pressure: f64, alt_pressure: f64, extra: f64) -> bool {
    extra.is_finite() && extra >= 0.
        && (extra == 0. || alt_length - base_length <= extra + EPS)
        && accept_pressure_detour(base_cost, alt_cost, base_length, alt_length, base_pressure, alt_pressure)
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(balance_gate_pressures, module)?)?;
    module.add_function(wrap_pyfunction!(accept_extra_detour, module)?)?;
    module.add_function(wrap_pyfunction!(gate_pressures, module)?)?;
    module.add_function(wrap_pyfunction!(accept_pressure_detour, module)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn occupied_slot_still_matters_after_the_demand_is_removed() {
        let rows = vec![(8, 1.5, 1., 0., 0., 0., 0.)];
        assert!(gate_pressures(rows.clone(), 1., 0.4)[0].1 < 1.);
        assert_eq!(balance_gate_pressures(rows, 1., 0.4), vec![(8, 4.)]);
    }

    #[test]
    fn only_contested_or_loaded_passages_cost_more() {
        let rows = vec![
            (1, 1.5, 0.0, 0.0, 0.0, 0.0, 199.0), // history alone
            (2, 4.5, 1.0, 1.0, 1.0, 0.0, 0.0),   // everyone fits
            (3, 1.5, 0.0, 1.0, 0.0, 0.0, 0.0),
            (4, 1.5, 0.0, 1.0, 1.0, 0.0, 0.0),   // overlapping projections
            (5, 1.5, 0.0, 0.0, 0.0, 1.0, 0.0),   // isolated pad loses its exit
            (6, 1.5, 0.0, 0.0, 0.0, 2.0, 0.0),   // exit already unusable
            (7, 1.5, 1.0, 0.0, 0.0, 0.0, 0.0),   // occupied bottleneck
        ];
        let prices = gate_pressures(rows, 1.0, 0.4);
        assert_eq!(prices.iter().map(|p| p.0).collect::<Vec<_>>(), vec![3, 4, 5, 7]);
        assert_eq!(prices[0].1, prices[1].1);
        assert!(prices[2].1 > prices[0].1 && prices[3].1 > 0.0);
    }

    #[test]
    fn pressure_is_bounded_and_scales_with_pitch() {
        let rows = vec![(2, 1.0, 0.0, 999.0, 999.0, 1.0, 999.0)];
        let price = gate_pressures(rows.clone(), 1.0, 0.4)[0].1;
        assert_eq!(price, 16.0 * 0.4);
        assert_eq!(2.0 * price, gate_pressures(rows, 1.0, 0.8)[0].1);
    }

    #[test]
    fn longer_paths_must_pay_for_their_extra_cost_by_relieving_contention() {
        assert!(accept_pressure_detour(10.0, 18.0, 10.0, 18.0, 12.0, 2.0));
        assert!(!accept_pressure_detour(10.0, 18.0, 10.0, 18.0, 12.0, 4.0));
        assert!(accept_pressure_detour(10.0, 8.0, 10.0, 8.0, 2.0, 3.0));
        assert!(accept_pressure_detour(10.0, 26.0, 10.0, 26.0, 100.0, 0.0));
        assert!(accept_pressure_detour(150., 260., 1., 110., 180., 20.));
        assert!(!accept_pressure_detour(150., 260., 1., 110., 130., 20.));
        assert!(accept_extra_detour(150., 260., 1., 110., 180., 20., 0.));
        assert!(!accept_extra_detour(150., 260., 1., 110., 180., 20., 50.));
        assert!(!accept_pressure_detour(10.0, f64::NAN, 10.0, 18.0, 12.0, 0.0));
    }
}
