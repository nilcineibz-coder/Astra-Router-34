//! One immutable native map per layer. NumPy views keep the owning Arc alive.
use numpy::{ndarray::ArrayD, Element, PyArrayDyn, PyArrayMethods, PyReadonlyArrayDyn};
use pyo3::{prelude::*, types::PyDict};
use std::collections::BTreeMap;
use std::sync::Arc;

enum Field {
    Indices(ArrayD<i32>),
    Geometry(ArrayD<f64>),
}

#[pyclass(frozen)]
pub struct FrozenMap {
    fields: Arc<BTreeMap<String, Field>>,
}

fn view<'py, T: Element>(
    field: &ArrayD<T>,
    owner: &Bound<'py, FrozenMap>,
) -> Bound<'py, PyArrayDyn<T>> {
    // SAFETY: the ndarray's base is a strong reference to this frozen owner. Its
    // Arc and all backing allocations are immutable for the owner's lifetime.
    // Disable writes before publishing the view; the owner exports no writable buffer.
    #[allow(unsafe_code)]
    let array = unsafe { PyArrayDyn::borrow_from_array(field, owner.clone().into_any()) };
    array.readwrite().make_nonwriteable();
    array
}
#[pymethods]
impl FrozenMap {
    #[new]
    fn new(indices: &Bound<'_, PyDict>, geometry: &Bound<'_, PyDict>) -> PyResult<Self> {
        let mut fields = BTreeMap::new();
        for (k, v) in indices {
            let a = v.extract::<PyReadonlyArrayDyn<'_, i32>>()?;
            fields.insert(k.extract()?, Field::Indices(a.as_array().to_owned()));
        }
        for (k, v) in geometry {
            let a = v.extract::<PyReadonlyArrayDyn<'_, f64>>()?;
            fields.insert(k.extract()?, Field::Geometry(a.as_array().to_owned()));
        }
        Ok(Self {
            fields: Arc::new(fields),
        })
    }

    fn views<'py>(this: Bound<'py, Self>) -> PyResult<Bound<'py, PyDict>> {
        let out = PyDict::new(this.py());
        for (name, f) in this.get().fields.iter() {
            match f {
                Field::Indices(a) => out.set_item(name, view(a, &this))?,
                Field::Geometry(a) => out.set_item(name, view(a, &this))?,
            }
        }
        Ok(out)
    }
}
