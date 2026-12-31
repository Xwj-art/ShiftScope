//! ShiftScope 原生扩展（纯 Rust，替代原 `_blf_fast_c.c` / `_asc_fast_c.c`，
//! 并新增信号解码内核 `decode_signal`）。
//!
//! 导出函数：
//! - `blf_parse(containers, start_timestamp, object_count)`
//! - `asc_parse(text)`
//! - `decode_signal(payloads, lengths, msg_len, bit_offset, bit_length, big_endian,
//!                  signed, is_float, integral_scale, scale, offset)`

mod asc;
mod blf;
mod blf_file;
mod decode;
mod unique;

use numpy::ndarray::{Array1, Array2};
use numpy::{IntoPyArray, PyArray1, PyReadonlyArray1, PyReadonlyArray2};
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyTuple};

/// 把 Frames 转成 Python 元组 `(fids, ts, datas[N,64], lens)`。
fn frames_to_py<'py>(py: Python<'py>, f: blf::Frames) -> PyResult<Bound<'py, PyTuple>> {
    let n = f.fids.len();
    let a_fids = Array1::from_vec(f.fids).into_pyarray(py);
    let a_ts = Array1::from_vec(f.ts).into_pyarray(py);
    let a_data = Array2::from_shape_vec((n, blf::MAX_DATA_LEN), f.data)
        .map_err(|e| PyValueError::new_err(format!("data reshape failed: {e}")))?
        .into_pyarray(py);
    let a_lens = Array1::from_vec(f.lens).into_pyarray(py);
    PyTuple::new(
        py,
        [
            a_fids.into_any(),
            a_ts.into_any(),
            a_data.into_any(),
            a_lens.into_any(),
        ],
    )
}

#[pyfunction]
fn blf_parse<'py>(
    py: Python<'py>,
    containers: &Bound<'py, PyAny>,
    start: f64,
    object_count: i64,
) -> PyResult<Bound<'py, PyTuple>> {
    let mut bufs: Vec<Bound<'py, PyBytes>> = Vec::new();
    for item in containers.try_iter()? {
        let item = item?;
        let b = item
            .cast::<PyBytes>()
            .map_err(|_| PyTypeError::new_err("container must be bytes"))?;
        bufs.push(b.clone());
    }
    let slices: Vec<&[u8]> = bufs.iter().map(|b| b.as_bytes()).collect();
    let res = py
        .detach(|| blf::scan_containers(&slices, start, object_count))
        .map_err(|e| match e {
            blf::BlfError::NoFrames => PyValueError::new_err("no frames"),
            blf::BlfError::CountCheck { found, expected } => PyValueError::new_err(format!(
                "frame count check failed: {found} vs {expected}"
            )),
        })?;
    frames_to_py(py, res)
}

#[pyfunction]
fn blf_parse_file<'py>(py: Python<'py>, path: &str) -> PyResult<Bound<'py, PyTuple>> {
    let res = py
        .detach(|| blf_file::parse_file(path))
        .map_err(|e| match e {
            blf_file::BlfFileError::Io(msg) | blf_file::BlfFileError::BadHeader(msg)
            | blf_file::BlfFileError::BadObject(msg) => PyValueError::new_err(msg),
            blf_file::BlfFileError::NoFrames => PyValueError::new_err("no frames"),
            blf_file::BlfFileError::CountCheck { found, expected } => PyValueError::new_err(
                format!("frame count check failed: {found} vs {expected}"),
            ),
        })?;
    frames_to_py(py, res)
}


/// 一次遍历文件读取多个报文的帧：返回每个报文的 (ts, datas[N,64], lens)。
/// 参数 group_starts 长度为「报文数+1」，第 g 组使用 f_cont/f_inner 的
/// [group_starts[g], group_starts[g+1]) 切片（由 Python 按目标 fid 拼好）。
#[pyfunction]
fn blf_read_fids<'py>(
    py: Python<'py>,
    path: &str,
    cont_off: PyReadonlyArray1<'py, u64>,
    cont_len: PyReadonlyArray1<'py, u64>,
    cont_method: PyReadonlyArray1<'py, u8>,
    f_cont: PyReadonlyArray1<'py, u32>,
    f_inner: PyReadonlyArray1<'py, u32>,
    group_starts: PyReadonlyArray1<'py, u32>,
) -> PyResult<Vec<Bound<'py, PyTuple>>> {
    let off = cont_off
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("cont_off not contiguous: {e}")))?;
    let len = cont_len
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("cont_len not contiguous: {e}")))?;
    let meth = cont_method
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("cont_method not contiguous: {e}")))?;
    let fcont = f_cont
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("f_cont not contiguous: {e}")))?;
    let finner = f_inner
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("f_inner not contiguous: {e}")))?;
    let starts = group_starts
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("group_starts not contiguous: {e}")))?;
    let groups = py
        .detach(|| blf_file::read_fids(path, off, len, meth, fcont, finner, starts))
        .map_err(map_blf_file_err)?;
    let mut out: Vec<Bound<'py, PyTuple>> = Vec::with_capacity(groups.len());
    for g in groups {
        out.push(frames_to_py(py, g)?);
    }
    Ok(out)
}

#[pyfunction]
fn asc_reject_unsupported(text: &str) -> Option<String> {
    asc::check_unsupported(text)
}

#[pyfunction]
fn asc_parse<'py>(py: Python<'py>, text: &str) -> PyResult<Bound<'py, PyTuple>> {
    let bytes = text.as_bytes();
    let res = py
        .detach(|| asc::parse_asc(bytes))
        .map_err(|_| PyValueError::new_err("no CAN frames parsed from ASC"))?;
    frames_to_py(py, res)
}

#[pyfunction]
fn asc_parse_grouped<'py>(py: Python<'py>, text: &str) -> PyResult<Bound<'py, PyTuple>> {
    let g = py
        .detach(|| asc::parse_grouped(text.as_bytes()))
        .map_err(|_| PyValueError::new_err("no CAN frames parsed from ASC"))?;
    let n = g.fids.len();
    let a_fids = Array1::from_vec(g.fids).into_pyarray(py);
    let a_ts = Array1::from_vec(g.ts).into_pyarray(py);
    let a_data = Array2::from_shape_vec((n, g.width), g.data)
        .map_err(|e| PyValueError::new_err(format!("data reshape failed: {e}")))?
        .into_pyarray(py);
    let a_lens = Array1::from_vec(g.lens).into_pyarray(py);
    let spans = PyDict::new(py);
    for (fid, s, e, count, tmin, tmax) in g.spans {
        spans.set_item(fid, (s as i64, e as i64, count, tmin, tmax))?;
    }
    PyTuple::new(
        py,
        [
            a_fids.into_any(),
            a_ts.into_any(),
            a_data.into_any(),
            a_lens.into_any(),
            spans.into_any(),
        ],
    )
}

#[pyfunction]
#[pyo3(signature = (
    payloads, lengths, msg_len, bit_offset, bit_length,
    big_endian, signed, is_float, integral_scale, scale, offset
))]
#[allow(clippy::too_many_arguments)]
fn decode_signal<'py>(
    py: Python<'py>,
    payloads: PyReadonlyArray2<'py, u8>,
    lengths: PyReadonlyArray1<'py, i64>,
    msg_len: usize,
    bit_offset: usize,
    bit_length: usize,
    big_endian: bool,
    signed: bool,
    is_float: bool,
    integral_scale: bool,
    scale: f64,
    offset: f64,
) -> PyResult<Bound<'py, PyArray1<f64>>> {
    let payload_view = payloads.as_array();
    let row_width = payload_view.shape()[1];
    let payload_slice = payloads
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("payloads must be contiguous: {e}")))?;
    let len_slice = lengths
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("lengths must be contiguous: {e}")))?;
    let spec = decode::SignalSpec {
        bit_offset,
        bit_length,
        big_endian,
        signed,
        is_float,
        integral_scale,
        scale,
        offset,
    };
    let out = py.detach(|| decode::decode_column(payload_slice, row_width, len_slice, msg_len, &spec));
    Ok(Array1::from_vec(out).into_pyarray(py))
}

#[pyfunction]
#[pyo3(signature = (loc, col, indices=None))]
fn assemble_values<'py>(
    loc: PyReadonlyArray1<'py, i64>,
    col: PyReadonlyArray1<'py, f64>,
    indices: Option<PyReadonlyArray1<'py, i64>>,
) -> PyResult<Bound<'py, PyArray1<f64>>> {
    let loc_slice = loc
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("loc must be contiguous: {e}")))?;
    let col_slice = col
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("col must be contiguous: {e}")))?;
    let u = col_slice.len();
    let n = loc_slice.len();
    let mut out: Vec<f64> = Vec::new();
    match indices {
        None => {
            out.reserve(n);
            for &j in loc_slice {
                if j < 0 || (j as usize) >= u {
                    return Err(PyValueError::new_err("loc index out of range"));
                }
                out.push(col_slice[j as usize]);
            }
        }
        Some(idx) => {
            let idx_slice = idx
                .as_slice()
                .map_err(|e| PyValueError::new_err(format!("indices must be contiguous: {e}")))?;
            out.reserve(idx_slice.len());
            for &i in idx_slice {
                if i < 0 || (i as usize) >= n {
                    return Err(PyValueError::new_err("time index out of range"));
                }
                let j = loc_slice[i as usize];
                if j < 0 || (j as usize) >= u {
                    return Err(PyValueError::new_err("loc index out of range"));
                }
                out.push(col_slice[j as usize]);
            }
        }
    }
    let py = loc.py();
    Ok(Array1::from_vec(out).into_pyarray(py))
}

#[pyfunction]
fn reorder_frames<'py>(
    py: Python<'py>,
    order: PyReadonlyArray1<'py, i64>,
    fids: PyReadonlyArray1<'py, i64>,
    timestamps: PyReadonlyArray1<'py, f64>,
    datas: PyReadonlyArray2<'py, u8>,
    dlen: PyReadonlyArray1<'py, i64>,
    width: usize,
) -> PyResult<Bound<'py, PyTuple>> {
    let order_s = order
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("order must be contiguous: {e}")))?;
    let fids_s = fids
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("fids must be contiguous: {e}")))?;
    let ts_s = timestamps
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("timestamps must be contiguous: {e}")))?;
    let dl_s = dlen
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("dlen must be contiguous: {e}")))?;
    let dview = datas.as_array();
    let n = order_s.len();
    if fids_s.len() != n || ts_s.len() != n || dl_s.len() != n || dview.shape()[0] != n {
        return Err(PyValueError::new_err("reorder_frames: array lengths mismatch"));
    }
    let row_width = dview.shape()[1];
    if width > row_width {
        return Err(PyValueError::new_err("reorder_frames: width exceeds row width"));
    }
    let data_s = datas
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("datas must be contiguous: {e}")))?;
    let res = py.detach(|| {
        let mut of = Vec::with_capacity(n);
        let mut ot = Vec::with_capacity(n);
        let mut od = vec![0u8; n * width];
        let mut ol = Vec::with_capacity(n);
        for (i, &oi) in order_s.iter().enumerate() {
            let idx = oi as usize;
            of.push(fids_s[idx]);
            ot.push(ts_s[idx]);
            ol.push(dl_s[idx]);
            let src = idx * row_width;
            let dst = i * width;
            od[dst..dst + width].copy_from_slice(&data_s[src..src + width]);
        }
        (of, ot, od, ol)
    });
    let (of, ot, od, ol) = res;
    let a_f = Array1::from_vec(of).into_pyarray(py);
    let a_t = Array1::from_vec(ot).into_pyarray(py);
    let a_d = Array2::from_shape_vec((n, width), od)
        .map_err(|e| PyValueError::new_err(format!("datas reshape failed: {e}")))?
        .into_pyarray(py);
    let a_l = Array1::from_vec(ol).into_pyarray(py);
    PyTuple::new(py, [a_f.into_any(), a_t.into_any(), a_d.into_any(), a_l.into_any()])
}

#[pyfunction]
fn unique_frames<'py>(
    py: Python<'py>,
    data: PyReadonlyArray2<'py, u8>,
    lens: PyReadonlyArray1<'py, i64>,
    width: usize,
) -> PyResult<Bound<'py, PyTuple>> {
    let view = data.as_array();
    let n = view.shape()[0];
    let row_width = view.shape()[1];
    if lens.as_array().len() != n {
        return Err(PyValueError::new_err("data rows and lens length mismatch"));
    }
    if width > row_width {
        return Err(PyValueError::new_err("width exceeds data row width"));
    }
    let dslice = data
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("data must be contiguous: {e}")))?;
    let lslice = lens
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("lens must be contiguous: {e}")))?;
    let res = unique::unique_frames(dslice, row_width, lslice, width);
    let u = res.lens.len();
    let a_loc = Array1::from_vec(res.loc).into_pyarray(py);
    let a_lens = Array1::from_vec(res.lens).into_pyarray(py);
    let a_mat = Array2::from_shape_vec((u, width), res.matrix)
        .map_err(|e| PyValueError::new_err(format!("matrix reshape failed: {e}")))?
        .into_pyarray(py);
    PyTuple::new(py, [a_loc.into_any(), a_lens.into_any(), a_mat.into_any()])
}

fn map_blf_file_err(e: blf_file::BlfFileError) -> PyErr {
    match e {
        blf_file::BlfFileError::Io(msg)
        | blf_file::BlfFileError::BadHeader(msg)
        | blf_file::BlfFileError::BadObject(msg) => PyValueError::new_err(msg),
        blf_file::BlfFileError::NoFrames => PyValueError::new_err("no frames"),
        blf_file::BlfFileError::CountCheck { found, expected } => {
            PyValueError::new_err(format!("frame count check failed: {found} vs {expected}"))
        }
    }
}

/// 构建 BLF 帧索引：返回 (s_fid, s_start, s_count, s_tmin, s_tmax,
/// f_cont, f_inner, c_off, c_len, c_method)。
#[pyfunction]
fn blf_index_file<'py>(py: Python<'py>, path: &str) -> PyResult<Bound<'py, PyTuple>> {
    let ix = py
        .detach(|| blf_file::index_file(path))
        .map_err(map_blf_file_err)?;
    let a = |v: Vec<i64>| Array1::from_vec(v).into_pyarray(py).into_any();
    let au = |v: Vec<u64>| Array1::from_vec(v).into_pyarray(py).into_any();
    let af = |v: Vec<f64>| Array1::from_vec(v).into_pyarray(py).into_any();
    PyTuple::new(
        py,
        [
            a(ix.s_fid),
            au(ix.s_start),
            au(ix.s_count),
            af(ix.s_tmin),
            af(ix.s_tmax),
            Array1::from_vec(ix.f_cont).into_pyarray(py).into_any(),
            Array1::from_vec(ix.f_inner).into_pyarray(py).into_any(),
            au(ix.c_off),
            au(ix.c_len),
            Array1::from_vec(ix.c_method).into_pyarray(py).into_any(),
        ],
    )
}

/// 按索引只读取目标报文的容器并解出帧：返回 (fids, ts, datas[N,64], lens)。
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn blf_read_fid<'py>(
    py: Python<'py>,
    path: &str,
    cont_off: PyReadonlyArray1<'py, u64>,
    cont_len: PyReadonlyArray1<'py, u64>,
    cont_method: PyReadonlyArray1<'py, u8>,
    f_cont: PyReadonlyArray1<'py, u32>,
    f_inner: PyReadonlyArray1<'py, u32>,
) -> PyResult<Bound<'py, PyTuple>> {
    let off = cont_off
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("cont_off not contiguous: {e}")))?;
    let len = cont_len
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("cont_len not contiguous: {e}")))?;
    let meth = cont_method
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("cont_method not contiguous: {e}")))?;
    let fcont = f_cont
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("f_cont not contiguous: {e}")))?;
    let finner = f_inner
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("f_inner not contiguous: {e}")))?;
    let res = py
        .detach(|| blf_file::read_fid(path, off, len, meth, fcont, finner))
        .map_err(map_blf_file_err)?;
    frames_to_py(py, res)
}

/// 构建 ASC 帧索引：返回 (s_fid, s_start, s_count, s_tmin, s_tmax, f_pos)。
#[pyfunction]
fn asc_index_file<'py>(py: Python<'py>, path: &str) -> PyResult<Bound<'py, PyTuple>> {
    let ix = py
        .detach(|| asc::index_file(path))
        .map_err(|e| match e {
            asc::AscError::NoFrames => PyValueError::new_err("no CAN frames parsed from ASC"),
            asc::AscError::Io(msg) => PyValueError::new_err(msg),
        })?;
    let a = |v: Vec<i64>| Array1::from_vec(v).into_pyarray(py).into_any();
    let au = |v: Vec<u64>| Array1::from_vec(v).into_pyarray(py).into_any();
    let af = |v: Vec<f64>| Array1::from_vec(v).into_pyarray(py).into_any();
    PyTuple::new(
        py,
        [
            a(ix.s_fid),
            au(ix.s_start),
            au(ix.s_count),
            af(ix.s_tmin),
            af(ix.s_tmax),
            au(ix.f_pos),
        ],
    )
}

/// 按行偏移读取 ASC 帧：返回 (fids, ts, datas[N,64], lens)。
#[pyfunction]
fn asc_read_at<'py>(
    py: Python<'py>,
    path: &str,
    offsets: PyReadonlyArray1<'py, u64>,
) -> PyResult<Bound<'py, PyTuple>> {
    let off = offsets
        .as_slice()
        .map_err(|e| PyValueError::new_err(format!("offsets not contiguous: {e}")))?;
    let res = py
        .detach(|| asc::read_at(path, off))
        .map_err(|e| match e {
            asc::AscError::NoFrames => PyValueError::new_err("no CAN frames parsed from ASC"),
            asc::AscError::Io(msg) => PyValueError::new_err(msg),
        })?;
    frames_to_py(py, res)
}

#[pymodule]
fn _shiftscope_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(blf_parse, m)?)?;
    m.add_function(wrap_pyfunction!(blf_parse_file, m)?)?;
    m.add_function(wrap_pyfunction!(blf_index_file, m)?)?;
    m.add_function(wrap_pyfunction!(blf_read_fid, m)?)?;
    m.add_function(wrap_pyfunction!(blf_read_fids, m)?)?;
    m.add_function(wrap_pyfunction!(asc_index_file, m)?)?;
    m.add_function(wrap_pyfunction!(asc_read_at, m)?)?;
    m.add_function(wrap_pyfunction!(asc_parse, m)?)?;
    m.add_function(wrap_pyfunction!(asc_parse_grouped, m)?)?;
    m.add_function(wrap_pyfunction!(asc_reject_unsupported, m)?)?;
    m.add_function(wrap_pyfunction!(decode_signal, m)?)?;
    m.add_function(wrap_pyfunction!(assemble_values, m)?)?;
    m.add_function(wrap_pyfunction!(unique_frames, m)?)?;
    m.add_function(wrap_pyfunction!(reorder_frames, m)?)?;
    Ok(())
}
