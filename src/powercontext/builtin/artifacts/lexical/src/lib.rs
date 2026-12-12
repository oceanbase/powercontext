// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Native lexical analysis for the default PowerContext runtime.

use pyo3::prelude::*;
use pyo3::types::PyString;

pub mod port;

#[pyfunction]
fn analyze_text(value: &Bound<'_, PyString>) -> PyResult<String> {
    // Surrogates are nonword separators; Python span wrappers replace each lone
    // surrogate one-for-one so caller-visible offsets keep their code points.
    let owned = value.to_string_lossy().into_owned();
    Ok(value.py().detach(move || port::analyze_text(&owned)))
}

#[pyfunction]
fn analyze_terms(value: &Bound<'_, PyString>) -> PyResult<Vec<(String, usize, usize)>> {
    let owned = value.to_string_lossy().into_owned();
    Ok(value.py().detach(move || port::analyze_terms(&owned)))
}

#[pyfunction]
fn normalize_text(value: &Bound<'_, PyString>) -> PyResult<String> {
    let owned = value.to_string_lossy().into_owned();
    Ok(value.py().detach(move || port::normalize(&owned)))
}

#[pyfunction]
fn normalize_with_spans(value: &Bound<'_, PyString>) -> PyResult<(String, Vec<(usize, usize)>)> {
    let owned = value.to_string_lossy().into_owned();
    Ok(value
        .py()
        .detach(move || port::normalize_with_spans(&owned)))
}

#[pymodule]
fn _lexical(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("UNICODE_VERSION", "16.0.0")?;
    m.add_function(wrap_pyfunction!(analyze_text, m)?)?;
    m.add_function(wrap_pyfunction!(analyze_terms, m)?)?;
    m.add_function(wrap_pyfunction!(normalize_text, m)?)?;
    m.add_function(wrap_pyfunction!(normalize_with_spans, m)?)?;
    Ok(())
}
