//! Scheduling and bounded quality tie-break for the independent experiment driver.
use std::{
    env,
    io::{self, Read},
};
const PLAN: [(usize, usize); 4] = [(8, 15), (4, 30), (2, 60), (1, 90)];
fn score(valid: usize, via: usize, mm: f64, paths: &[Vec<(f64, f64)>]) -> (f64, usize, f64) {
    let (mut bends, mut off) = (0, 0.);
    for line in paths {
        let mut prev = None;
        for ab in line.windows(2) {
            let (dx, dy) = (ab[1].0 - ab[0].0, ab[1].1 - ab[0].1);
            let len = dx.hypot(dy);
            if len < 1e-7 {
                continue;
            }
            let axis = (dx / len, dy / len);
            if (4. * dy.atan2(dx)).sin().abs() > (4f64.to_radians()).sin() {
                off += len
            }
            if let Some((x, y)) = prev {
                if x * axis.0 + y * axis.1 < 2f64.to_radians().cos() {
                    bends += 1;
                }
            }
            prev = Some(axis);
        }
    }
    let n = valid.max(1) as f64;
    let cost = bends as f64 / n + 2. * via as f64 / n + mm / (n * 50.) + 2. * off / mm.max(1e-6);
    (valid as f64 + 0.9 / (1. + cost), bends, off)
}
fn main() {
    if env::args().nth(1).as_deref() == Some("plan") {
        for (n, m) in PLAN {
            println!("{n} {m}")
        }
        return;
    }
    let mut input = String::new();
    io::stdin().read_to_string(&mut input).unwrap();
    let mut it = input.split_whitespace();
    let valid = it.next().unwrap().parse().unwrap();
    let via = it.next().unwrap().parse().unwrap();
    let mm = it.next().unwrap().parse().unwrap();
    let mut lines = vec![];
    while let Some(count) = it.next() {
        let mut line = vec![];
        for _ in 0..count.parse::<usize>().unwrap() {
            line.push((
                it.next().unwrap().parse().unwrap(),
                it.next().unwrap().parse().unwrap(),
            ));
        }
        lines.push(line);
    }
    let (s, b, o) = score(valid, via, mm, &lines);
    println!("{s} {b} {o}");
}
#[test]
fn timing() {
    assert_eq!(PLAN.iter().map(|(n, m)| n * m).sum::<usize>() + 30, 480);
}
#[test]
fn precedence() {
    assert!(score(11, 1000, 1e6, &[]).0 > score(10, 0, 0., &[]).0);
}
#[test]
fn geometry() {
    let straight = score(3, 0, 2., &[vec![(0., 0.), (1., 0.), (2., 0.)]]);
    let bent = score(3, 0, 2., &[vec![(0., 0.), (1., 0.), (1., 1.)]]);
    assert!(straight.0 > bent.0 && bent.1 == 1);
    assert!(score(3, 0, 2., &[vec![(0., 0.), (1., 0.3)]]).2 > 0.);
}
