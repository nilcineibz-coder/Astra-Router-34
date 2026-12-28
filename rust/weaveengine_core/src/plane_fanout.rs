use pyo3::prelude::*;
type Point = (f64, f64);

// Probe shortest necks first. Geometry predicates use the router's resolved
// project rules, including fixed copper and the inflated internal plane.
fn plane_fanout_paths(origin: Point, reach: f64, grid: f64) -> PyResult<Vec<Vec<Point>>> {
    if !reach.is_finite() || !grid.is_finite() || grid < 0.025 || reach < 0.0 || reach > 2.0 {
        return Err(crate::invalid("invalid plane fanout dimensions"));
    }
    let n = (reach/grid).floor() as i32;
    let mut paths = Vec::new();
    for i in -n..=n { for j in -n..=n {
        let (x,y) = (i as f64*grid,j as f64*grid);
        let length=x.hypot(y);
        if length==0.0 || length>reach {continue;}
        let end=(origin.0+x,origin.1+y);
        paths.push((length,vec![origin,end]));
        let d=x.abs().min(y.abs());
        if d>0.0 && x.abs()!=y.abs() {
            let diagonal=(x.signum()*d,y.signum()*d);
            let bent=length.max(d*2f64.sqrt()+(x.abs()-y.abs()).abs());
            if bent<=reach {
                for bend in [(origin.0+diagonal.0,origin.1+diagonal.1),(end.0-diagonal.0,end.1-diagonal.1)] {
                    paths.push((bent,vec![origin,bend,end]));
                }
            }
        }
    }}
    paths.sort_by(|a,b|a.0.total_cmp(&b.0));
    Ok(paths.into_iter().map(|(_,p)|p).collect())
}

fn search<E>(paths: &[Vec<Point>], max_level: usize, mut inside: impl FnMut(Point) -> Result<bool,E>,
             mut legal: impl FnMut(&[Point],usize) -> Result<bool,E>) -> Result<(Option<(Vec<Point>,usize)>, &'static str), E> {
    let mut reason = "fora_do_plano";
    for level in 0..=max_level {
        for path in paths {
            if !inside(*path.last().unwrap())? {continue;}
            reason = "sem_espaco";
            if legal(path,level)? {return Ok((Some((path.clone(),level)), "resolvido"));}
        }
    }
    Ok((None,reason))
}

#[pyfunction]
pub fn plane_fanout_search(py: Python<'_>, origin: Point, reach: f64, grid: f64, max_level: usize,
                          inside: PyObject, legal: PyObject) -> PyResult<(Option<(Vec<Point>,usize)>, &'static str)> {
    let paths=plane_fanout_paths(origin,reach,grid)?;
    search(&paths,max_level.min(4),|p|inside.call1(py,(p,))?.extract(py),
           |p,l|legal.call1(py,(p.to_vec(),l))?.extract(py))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn sample(plane: bool, clearance: f64, required: f64) -> bool {
        let paths=plane_fanout_paths((0.,0.),1.,0.1).unwrap();
        let (found,_) = search(&paths,4,|_|Ok::<_,()>(plane),|_,_|Ok(clearance >= required)).unwrap();
        found.is_some()
    }
    #[test] fn isolated_pad(){assert!(sample(true,2.,0.2));}
    #[test] fn blocked_pad(){assert!(!sample(true,0.,0.2));}
    #[test] fn outside_plane(){assert!(!sample(false,2.,0.2));}
    #[test] fn protected_gap(){assert!(!sample(true,0.4,0.8));}
}
