/// Two-dimensional compensated norm. The correction to the rounded square root
/// follows the accumulation order used by CPython 3.12 math.hypot.
pub fn hypot(x: f64, y: f64) -> f64 {
    let largest = x.abs().max(y.abs());
    if largest == 0.0 || !largest.is_finite() {
        return largest;
    }
    if largest < f64::MIN_POSITIVE {
        return f64::MIN_POSITIVE * hypot(x / f64::MIN_POSITIVE, y / f64::MIN_POSITIVE);
    }
    let exponent = ((largest.to_bits() >> 52) as i32) - 1022;
    let scale = 2f64.powi(-exponent);
    let mut sum = 1.0;
    let mut product_error = 0.0;
    let mut addition_error = 0.0;
    for value in [x * scale, y * scale] {
        let product = value * value;
        product_error += value.mul_add(value, -product);
        let next = sum + product;
        addition_error += product - (next - sum);
        sum = next;
    }
    let h = ((sum - 1.0) + (product_error + addition_error)).sqrt();
    let product = -h * h;
    product_error += (-h).mul_add(h, -product);
    let next = sum + product;
    addition_error += product - (next - sum);
    let residual = (next - 1.0) + (product_error + addition_error);
    (h + residual / (2. * h)) / scale
}
