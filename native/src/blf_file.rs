//! BLF 单遍文件解析：一次 read 全文件 + rayon 并行解压 LOBJ zlib 容器 + 扫描帧。
//!
//! 等价于 `blf_fast._read_containers` + `blf_fast._extract_from_containers`，
//! 但消除 Python 逐对象 read/unpack 与 GIL 串行 zlib 解压；容器输出严格按
//! 原文件顺序拼接，保证帧序与时间戳语义不变。

use std::collections::HashMap;
use std::fs;
use std::io::{Read, Seek, SeekFrom};

use flate2::read::ZlibDecoder;
use rayon::prelude::*;

use crate::blf::{self, Frames, MAX_DATA_LEN};

const FILE_HEADER_SIZE: usize = 72;
const MIN_HEADER_SIZE: usize = 144;
const OBJ_BASE_SIZE: usize = 16;
const CONTAINER_SIZE: usize = 16;
const LOG_CONTAINER: u32 = 10;
const ZLIB_DEFLATE: u16 = 2;

#[derive(Debug)]
pub enum BlfFileError {
    Io(String),
    BadHeader(String),
    BadObject(String),
    NoFrames,
    CountCheck { found: usize, expected: i64 },
}

/// Howard Hinnant civil-from-days 逆运算：年月日 → 距 1970-01-01 的天数。
fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = (if y >= 0 { y } else { y - 399 }) / 400;
    let yoe = y - era * 400;
    let mp = m + if m > 2 { -3 } else { 9 };
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719_468
}

/// SYSTEMTIME(8×u16) → Unix 秒（UTC），与 Python datetime.timestamp 等价。
fn systemtime_ts(st: &[u16; 8]) -> f64 {
    let days = days_from_civil(st[0] as i64, st[1] as i64, st[3] as i64);
    let secs = days * 86400
        + (st[4] as i64) * 3600
        + (st[5] as i64) * 60
        + (st[6] as i64);
    secs as f64 + (st[7] as f64) * 1e-3
}

#[inline]
fn rd16(a: &[u8], i: usize) -> u16 {
    u16::from_le_bytes([a[i], a[i + 1]])
}
#[inline]
fn rd32(a: &[u8], i: usize) -> u32 {
    u32::from_le_bytes([a[i], a[i + 1], a[i + 2], a[i + 3]])
}

struct Container<'a> {
    method: u16,
    data: &'a [u8],
    uncompressed: usize,
}

/// 一次读取并解析 BLF 文件，返回扫描后的全部 CAN 帧。
pub fn parse_file(path: &str) -> Result<Frames, BlfFileError> {
    let bytes = fs::read(path).map_err(|e| BlfFileError::Io(e.to_string()))?;
    if bytes.len() < FILE_HEADER_SIZE || &bytes[0..4] != b"LOGG" {
        return Err(BlfFileError::BadHeader("invalid BLF header".into()));
    }
    let header_size = rd32(&bytes, 4) as usize;
    let object_count = rd32(&bytes, 32) as i64;
    let mut st = [0u16; 8];
    for i in 0..8 {
        st[i] = rd16(&bytes, 40 + i * 2);
    }
    let start = systemtime_ts(&st);

    let mut pos = if header_size >= MIN_HEADER_SIZE {
        header_size
    } else {
        MIN_HEADER_SIZE
    };
    if pos > bytes.len() {
        return Err(BlfFileError::BadHeader("header_size past EOF".into()));
    }
    let mut containers: Vec<Container<'_>> = Vec::new();
    // 文件可能在最后一个 LOBJ 容器中间截断（采集程序异常退出）；与 python-can
    // 一致：尽量解析已经落盘的完整对象，不因尾部截断放弃整个文件。
    let mut truncated = false;
    while pos + OBJ_BASE_SIZE <= bytes.len() {
        if &bytes[pos..pos + 4] != b"LOBJ" {
            return Err(BlfFileError::BadObject(format!("bad LOBJ magic at {pos}")));
        }
        let obj_size = rd32(&bytes, pos + 8) as usize;
        let obj_type = rd32(&bytes, pos + 12);
        if obj_size < OBJ_BASE_SIZE {
            return Err(BlfFileError::BadObject(format!("bad obj_size at {pos}")));
        }
        let avail = bytes.len() - pos;
        if obj_size > avail {
            truncated = true; // 尾部 LOBJ 未写完整
        }
        let clamped = obj_size.min(avail);
        let body = &bytes[pos + OBJ_BASE_SIZE..pos + clamped];
        if obj_type == LOG_CONTAINER {
            if body.len() < CONTAINER_SIZE {
                break;
            }
            let method = rd16(body, 0);
            let uncompressed = rd32(body, 8) as usize;
            containers.push(Container {
                method,
                data: &body[CONTAINER_SIZE..],
                uncompressed,
            });
        }
        pos += clamped + (clamped % 4);
        if truncated {
            break;
        }
    }

    let ncont = containers.len();
    let per: Vec<Option<(Frames, bool)>> = containers
        .par_iter()
        .map(|c| {
            if c.method == ZLIB_DEFLATE {
                let mut dec = ZlibDecoder::new(c.data);
                let mut out = Vec::with_capacity(c.uncompressed.min(4 << 20));
                // zlib 流被截断时 read_to_end 会报错，但 out 中已解压的数据仍含
                // 完整帧；python-can 用 decompressobj().decompress() 同样保留这部分。
                let stream_ok = dec.read_to_end(&mut out).is_ok();
                let mut f = Frames::with_capacity(256);
                blf::scan_container(&mut f, &out, start);
                Some((f, stream_ok))
            } else if c.method == 0 {
                let mut f = Frames::with_capacity(256);
                blf::scan_container(&mut f, c.data, start);
                Some((f, true))
            } else {
                None // 未知压缩：跳过
            }
        })
        .collect();

    let est = if object_count > 0 {
        (object_count as usize).clamp(1024, 4_000_000)
    } else {
        8192
    };
    let mut total = Frames::with_capacity(est);
    for item in per {
        if let Some((f, stream_ok)) = item {
            if !stream_ok {
                truncated = true;
            }
            total.fids.extend_from_slice(&f.fids);
            total.ts.extend_from_slice(&f.ts);
            total.data.extend_from_slice(&f.data);
            total.lens.extend_from_slice(&f.lens);
        }
    }
    if total.fids.is_empty() {
        return Err(BlfFileError::NoFrames);
    }
    // 文件头 object_count 是完整采集时的对象总数；截断文件必然小于该值，不做校验
    let tolerance = (ncont as i64 * 2).max(10);
    if !truncated && object_count > 0 && (total.fids.len() as i64) + tolerance < object_count {
        return Err(BlfFileError::CountCheck {
            found: total.fids.len(),
            expected: object_count,
        });
    }
    debug_assert_eq!(total.data.len(), total.fids.len() * MAX_DATA_LEN);
    Ok(total)
}


/// BLF 轻量帧索引：容器定位表 + 按报文 ID 分组的帧位置（容器号 + 容器内偏移）。
pub struct BlfIndex {
    pub s_fid: Vec<i64>,
    pub s_start: Vec<u64>,
    pub s_count: Vec<u64>,
    pub s_tmin: Vec<f64>,
    pub s_tmax: Vec<f64>,
    pub f_cont: Vec<u32>,
    pub f_inner: Vec<u32>,
    pub c_off: Vec<u64>,
    pub c_len: Vec<u64>,
    pub c_method: Vec<u8>,
}

struct LocatedContainer<'a> {
    method: u16,
    data: &'a [u8],
    off: u64,
    len: u64,
}

/// 扫描文件一次，产出帧索引：不解码信号，不保留全帧载荷矩阵。
pub fn index_file(path: &str) -> Result<BlfIndex, BlfFileError> {
    let bytes = fs::read(path).map_err(|e| BlfFileError::Io(e.to_string()))?;
    if bytes.len() < FILE_HEADER_SIZE || &bytes[0..4] != b"LOGG" {
        return Err(BlfFileError::BadHeader("invalid BLF header".into()));
    }
    let header_size = rd32(&bytes, 4) as usize;
    let object_count = rd32(&bytes, 32) as i64;
    let mut st = [0u16; 8];
    for i in 0..8 {
        st[i] = rd16(&bytes, 40 + i * 2);
    }
    let start = systemtime_ts(&st);

    let mut pos = if header_size >= MIN_HEADER_SIZE {
        header_size
    } else {
        MIN_HEADER_SIZE
    };
    if pos > bytes.len() {
        return Err(BlfFileError::BadHeader("header_size past EOF".into()));
    }
    let mut containers: Vec<LocatedContainer<'_>> = Vec::new();
    let mut truncated = false;
    while pos + OBJ_BASE_SIZE <= bytes.len() {
        if &bytes[pos..pos + 4] != b"LOBJ" {
            return Err(BlfFileError::BadObject(format!("bad LOBJ magic at {pos}")));
        }
        let obj_size = rd32(&bytes, pos + 8) as usize;
        let obj_type = rd32(&bytes, pos + 12);
        if obj_size < OBJ_BASE_SIZE {
            return Err(BlfFileError::BadObject(format!("bad obj_size at {pos}")));
        }
        let avail = bytes.len() - pos;
        if obj_size > avail {
            truncated = true;
            // 文件在尾部 LOBJ 中间截断：容器内容按实际可读字节保留
        }
        let clamped = obj_size.min(avail);
        let body = &bytes[pos + OBJ_BASE_SIZE..pos + clamped];
        if obj_type == LOG_CONTAINER && body.len() >= CONTAINER_SIZE {
            let method = rd16(body, 0);
            containers.push(LocatedContainer {
                method,
                data: &body[CONTAINER_SIZE..],
                off: (pos + OBJ_BASE_SIZE + CONTAINER_SIZE) as u64,
                len: (clamped.saturating_sub(OBJ_BASE_SIZE + CONTAINER_SIZE)) as u64,
            });
        }
        pos += clamped + (clamped % 4);
        if truncated {
            break;
        }
    }

    let ncont = containers.len();
    let per: Vec<Option<blf::IndexFrames>> = containers
        .par_iter()
        .map(|c| {
            if c.method == ZLIB_DEFLATE {
                let mut dec = ZlibDecoder::new(c.data);
                let mut out = Vec::with_capacity(64 * 1024);
                let stream_ok = dec.read_to_end(&mut out).is_ok();
                let mut ix = blf::IndexFrames::with_capacity(256);
                blf::scan_container_refs(&mut ix, &out, start);
                Some(ix)
            } else if c.method == 0 {
                let mut ix = blf::IndexFrames::with_capacity(256);
                blf::scan_container_refs(&mut ix, c.data, start);
                Some(ix)
            } else {
                None
            }
        })
        .collect();

    let mut c_off = Vec::with_capacity(ncont);
    let mut c_len = Vec::with_capacity(ncont);
    let mut c_method = Vec::with_capacity(ncont);
    for c in &containers {
        c_off.push(c.off);
        c_len.push(c.len);
        c_method.push(if c.method == ZLIB_DEFLATE { 2 } else if c.method == 0 { 0 } else { 255 });
    }

    let mut fids: Vec<i64> = Vec::new();
    let mut ts_all: Vec<f64> = Vec::new();
    let mut cont_all: Vec<u32> = Vec::new();
    let mut inner_all: Vec<u32> = Vec::new();
    for (ci, item) in per.into_iter().enumerate() {
        if let Some(ix) = item {
            let c = ci as u32;
            for k in 0..ix.fids.len() {
                fids.push(ix.fids[k]);
                ts_all.push(ix.ts[k]);
                cont_all.push(c);
                inner_all.push(ix.inner[k]);
            }
        }
    }
    let n = fids.len();
    if n == 0 {
        return Err(BlfFileError::NoFrames);
    }
    let tolerance = (ncont as i64 * 2).max(10);
    if !truncated && object_count > 0 && (n as i64) + tolerance < object_count {
        return Err(BlfFileError::CountCheck {
            found: n,
            expected: object_count,
        });
    }

    // 按 fid 稳定排序（同 fid 内保持文件时间/容器顺序），并生成分组边界
    let mut order: Vec<u32> = (0..n as u32).collect();
    order.sort_by_key(|&i| fids[i as usize]);
    let mut sorted_fid = Vec::with_capacity(n);
    let mut sorted_ts = Vec::with_capacity(n);
    let mut f_cont = Vec::with_capacity(n);
    let mut f_inner = Vec::with_capacity(n);
    for &oi in &order {
        let i = oi as usize;
        sorted_fid.push(fids[i]);
        sorted_ts.push(ts_all[i]);
        f_cont.push(cont_all[i]);
        f_inner.push(inner_all[i]);
    }
    let mut s_fid = Vec::new();
    let mut s_start = Vec::new();
    let mut s_count = Vec::new();
    let mut s_tmin = Vec::new();
    let mut s_tmax = Vec::new();
    let mut i = 0usize;
    while i < n {
        let fid = sorted_fid[i];
        let st = i;
        let mut tmin = f64::INFINITY;
        let mut tmax = f64::NEG_INFINITY;
        while i < n && sorted_fid[i] == fid {
            let t = sorted_ts[i];
            if t < tmin { tmin = t; }
            if t > tmax { tmax = t; }
            i += 1;
        }
        s_fid.push(fid);
        s_start.push(st as u64);
        s_count.push((i - st) as u64);
        s_tmin.push(tmin);
        s_tmax.push(tmax);
    }
    Ok(BlfIndex {
        s_fid, s_start, s_count, s_tmin, s_tmax,
        f_cont, f_inner, c_off, c_len, c_method,
    })
}

/// 按索引只读目标报文所在的容器，并只解出这些帧（返回 Frames）。
pub fn read_fid(
    path: &str,
    cont_off: &[u64],
    cont_len: &[u64],
    cont_method: &[u8],
    f_cont: &[u32],
    f_inner: &[u32],
) -> Result<Frames, BlfFileError> {
    let mut file = fs::File::open(path).map_err(|e| BlfFileError::Io(e.to_string()))?;
    let mut head = [0u8; FILE_HEADER_SIZE];
    file.read_exact(&mut head).map_err(|e| BlfFileError::Io(e.to_string()))?;
    if &head[0..4] != b"LOGG" {
        return Err(BlfFileError::BadHeader("invalid BLF header".into()));
    }
    let mut st = [0u16; 8];
    for i in 0..8 {
        st[i] = rd16(&head, 40 + i * 2);
    }
    let start = systemtime_ts(&st);

    let mut out = Frames::with_capacity(f_cont.len());
    let mut i = 0usize;
    while i < f_cont.len() {
        let c = f_cont[i] as usize;
        let mut j = i;
        while j < f_cont.len() && f_cont[j] as usize == c {
            j += 1;
        }
        if c < cont_off.len() {
            let off = cont_off[c];
            let len = cont_len[c] as usize;
            let method = cont_method[c];
            let mut raw = vec![0u8; len];
            if file.seek(SeekFrom::Start(off)).is_ok() && file.read_exact(&mut raw).is_ok() {
                let decomp: Option<Vec<u8>> = if method == 2 {
                    let mut dec = ZlibDecoder::new(&raw[..]);
                    let mut d = Vec::with_capacity(64 * 1024);
                    let _ = dec.read_to_end(&mut d);
                    Some(d)
                } else {
                    None
                };
                let slice: &[u8] = match method {
                    2 => decomp.as_deref().unwrap_or(&[]),
                    0 => &raw,
                    _ => &[],
                };
                for k in i..j {
                    let inner = f_inner[k] as usize;
                    if inner + 16 <= slice.len() {
                        if let Some(fr) = blf::parse_frame_at(slice, inner, start) {
                            out.fids.push(fr.fid);
                            out.ts.push(fr.ts);
                            out.data.extend_from_slice(&fr.payload);
                            out.lens.push(fr.dlen as i64);
                        }
                    }
                }
            }
        }
        i = j;
    }
    Ok(out)
}

/// 一次遍历文件读取多组报文帧（每组一个 fid / 一组目标位置）。
///
/// 与 `read_fid` 语义相同，但多个 fid 共享同一次容器读取与 zlib 解压：
/// 一个 BLF 文件的报文几乎分布在每个容器里，按 fid 逐个读会把整个文件
/// 解压 N 遍（113 个报文 × 0.33s ≈ 37s）；这里只解压一遍，再按各 fid 的
/// 容器内偏移提取帧，批量加载曲线/信号时按报文数线性放大收益。
/// 返回长度为 `group_starts.len()-1` 的 Frames 列表，每组帧保持文件顺序。
pub fn read_fids(
    path: &str,
    cont_off: &[u64],
    cont_len: &[u64],
    cont_method: &[u8],
    f_cont: &[u32],
    f_inner: &[u32],
    group_starts: &[u32],
) -> Result<Vec<Frames>, BlfFileError> {
    let n_groups = group_starts.len().saturating_sub(1);
    let mut counts = vec![0usize; n_groups];
    // 容器号 → [(组号, 容器内帧偏移)]，每个容器只解压一次
    let mut by_cont: HashMap<u32, Vec<(u32, u32)>> = HashMap::new();
    for g in 0..n_groups {
        let s = group_starts[g] as usize;
        let e = (group_starts[g + 1] as usize).min(f_cont.len());
        if e <= s {
            continue;
        }
        counts[g] = e - s;
        for k in s..e {
            by_cont
                .entry(f_cont[k])
                .or_default()
                .push((g as u32, f_inner[k]));
        }
    }
    let mut out: Vec<Frames> = (0..n_groups)
        .map(|g| Frames::with_capacity(counts[g].min(1 << 20)))
        .collect();
    if by_cont.is_empty() {
        return Ok(out);
    }

    let mut file = fs::File::open(path).map_err(|e| BlfFileError::Io(e.to_string()))?;
    let mut head = [0u8; FILE_HEADER_SIZE];
    file.read_exact(&mut head)
        .map_err(|e| BlfFileError::Io(e.to_string()))?;
    if &head[0..4] != b"LOGG" {
        return Err(BlfFileError::BadHeader("invalid BLF header".into()));
    }
    let mut st = [0u16; 8];
    for i in 0..8 {
        st[i] = rd16(&head, 40 + i * 2);
    }
    let start = systemtime_ts(&st);

    // 关键：按容器文件偏移顺序处理，保证每组帧仍按时间/文件顺序追加
    let mut keys: Vec<u32> = by_cont.keys().copied().collect();
    keys.sort_unstable();
    for cid in keys {
        let c = cid as usize;
        if c >= cont_off.len() {
            continue;
        }
        let off = cont_off[c];
        let len = cont_len[c] as usize;
        let method = cont_method[c];
        let mut raw = vec![0u8; len];
        if file.seek(SeekFrom::Start(off)).is_err() || file.read_exact(&mut raw).is_err() {
            continue;
        }
        let decomp: Option<Vec<u8>> = if method == 2 {
            let mut dec = ZlibDecoder::new(&raw[..]);
            let mut d = Vec::with_capacity(64 * 1024);
            let _ = dec.read_to_end(&mut d);
            Some(d)
        } else {
            None
        };
        let slice: &[u8] = match method {
            2 => decomp.as_deref().unwrap_or(&[]),
            0 => &raw,
            _ => &[],
        };
        let entries = &by_cont[&cid];
        for &(g, inner) in entries {
            let idx = inner as usize;
            if idx + 16 <= slice.len() {
                if let Some(fr) = blf::parse_frame_at(slice, idx, start) {
                    out[g as usize].push(fr.fid, fr.ts, fr.payload, fr.dlen);
                }
            }
        }
    }
    Ok(out)
}
