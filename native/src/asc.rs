//! CANoe ASC 帧扫描（原 `_asc_fast_c.c` 的 Rust 版本）。
//!
//! 按固定列格式逐行解析经典 CAN 数据帧，产出与 BLF 相同的四个数组：
//! `(fids: int64[], timestamps: float64[], datas: uint8[N,64], lengths: int64[])`。
//! 不符合格式的行（注释/元数据/其他帧类型）跳过；错误帧产出 fid=0、空负载占位帧，
//! 与 python-can / 纯 Python 回退路径一致。

use memchr::memchr;

use crate::blf::{Frames, MAX_DATA_LEN};

const EXT_ID_MASK: u32 = 0x1FFF_FFFF;

#[derive(Debug)]
pub enum AscError {
    NoFrames,
    Io(String),
}

#[inline]
fn skip_ws(line: &[u8], mut p: usize) -> usize {
    while p < line.len() && (line[p] == b' ' || line[p] == b'\t') {
        p += 1;
    }
    p
}

#[inline]
fn token(line: &[u8], p: usize) -> &[u8] {
    let mut q = p;
    while q < line.len()
        && line[q] != b' '
        && line[q] != b'\t'
        && line[q] != b'\r'
        && line[q] != b'\n'
    {
        q += 1;
    }
    &line[p..q]
}

#[inline]
fn hex_val(c: u8) -> Option<u32> {
    match c {
        b'0'..=b'9' => Some((c - b'0') as u32),
        b'a'..=b'f' => Some((c - b'a' + 10) as u32),
        b'A'..=b'F' => Some((c - b'A' + 10) as u32),
        _ => None,
    }
}

/// 解析十六进制 CAN ID（可带 'x' 扩展标志）。
fn parse_can_id(tok: &[u8]) -> Option<u32> {
    let mut n = tok.len();
    if n == 0 {
        return None;
    }
    if tok[n - 1] == b'x' || tok[n - 1] == b'X' {
        n -= 1;
    }
    if n == 0 || n > 8 {
        return None;
    }
    let mut v: u32 = 0;
    for &c in &tok[..n] {
        v = (v << 4) | hex_val(c)?;
    }
    Some(v)
}

/// 解析两个字符的十六进制字节。
#[inline]
fn parse_hex_byte(tok: &[u8]) -> Option<u8> {
    if tok.len() != 2 {
        return None;
    }
    let hi = hex_val(tok[0])?;
    let lo = hex_val(tok[1])?;
    Some(((hi << 4) | lo) as u8)
}

/// 单行解析结果（全量解析与索引读取共用同一套规则，保证逐帧一致）。
struct ParsedLine {
    fid: i64,
    ts: f64,
    payload: [u8; MAX_DATA_LEN],
    dlen: usize,
}

/// 解析一行文本（字节），不是经典 CAN 数据帧 / 错误帧占位时返回 None。
fn parse_line(line: &[u8]) -> Option<ParsedLine> {
    let mut p = skip_ws(line, 0);
    // 注释行或空行
    if p >= line.len() || line[p] == b'/' || line[p] == b';' {
        return None;
    }

    // 字段1: 时间戳（秒）
    let tok = token(line, p);
    let l = tok.len();
    if l == 0 || l >= 64 {
        return None;
    }
    let ts: f64 = std::str::from_utf8(tok).ok()?.parse::<f64>().ok()?;
    p = skip_ws(line, p + l);

    // 字段2: 通道号（忽略）
    let tok = token(line, p);
    let l = tok.len();
    if l == 0 {
        return None;
    }
    p = skip_ws(line, p + l);

    // 字段3: CAN ID 或错误帧标记（如 "ErrorFrame"）
    let tok = token(line, p);
    let l = tok.len();
    let cid = match parse_can_id(tok) {
        Some(id) => id,
        None => {
            // 错误帧：python-can 产出 arbitration_id=0、空 data 的 Message。
            return Some(ParsedLine {
                fid: 0,
                ts,
                payload: [0u8; MAX_DATA_LEN],
                dlen: 0,
            });
        }
    };
    p = skip_ws(line, p + l);

    // 字段4: 方向 Rx/Tx（忽略）
    let tok = token(line, p);
    let l = tok.len();
    if l == 0 {
        return None;
    }
    p = skip_ws(line, p + l);

    // 字段5: 必须是 'd'（经典 CAN 数据帧）
    let tok = token(line, p);
    let l = tok.len();
    if l != 1 || tok[0] != b'd' {
        return None;
    }
    p = skip_ws(line, p + l);

    // 字段6: 数据长度
    let tok = token(line, p);
    let l = tok.len();
    if l == 0 {
        return None;
    }
    let mut dlen: u32 = 0;
    for &c in tok {
        if !c.is_ascii_digit() {
            return None;
        }
        dlen = dlen.checked_mul(10)?.checked_add((c - b'0') as u32)?;
    }
    if dlen as usize > MAX_DATA_LEN {
        return None;
    }
    p = skip_ws(line, p + l);

    let mut payload = [0u8; MAX_DATA_LEN];
    let mut base = p;
    for b in 0..dlen as usize {
        base = skip_ws(line, base);
        let tok = token(line, base);
        match parse_hex_byte(tok) {
            Some(v) => {
                payload[b] = v;
                base += tok.len();
            }
            None => break, // 残缺数据：剩余保持 0
        }
    }
    Some(ParsedLine {
        fid: (cid & EXT_ID_MASK) as i64,
        ts,
        payload,
        dlen: dlen as usize,
    })
}

/// 解析整行文本。`text` 为 UTF-8 字节。
pub fn parse_asc(text: &[u8]) -> Result<Frames, AscError> {
    let mut f = Frames::with_capacity(8192);
    let end = text.len();
    let mut cur = 0usize;

    while cur < end {
        let line_end = match memchr(b'\n', &text[cur..]) {
            Some(off) => cur + off,
            None => end,
        };
        let line = &text[cur..line_end];
        cur = if line_end >= end { end + 1 } else { line_end + 1 };

        if let Some(pl) = parse_line(line) {
            f.fids.push(pl.fid);
            f.ts.push(pl.ts);
            f.data.extend_from_slice(&pl.payload);
            f.lens.push(pl.dlen as i64);
        }
    }

    if f.len() == 0 {
        return Err(AscError::NoFrames);
    }
    Ok(f)
}

/// ASC 轻量帧索引：按报文 ID 分组的行字节偏移。
pub struct AscIndex {
    pub s_fid: Vec<i64>,
    pub s_start: Vec<u64>,
    pub s_count: Vec<u64>,
    pub s_tmin: Vec<f64>,
    pub s_tmax: Vec<f64>,
    pub f_pos: Vec<u64>,
}

/// 扫描 ASC 文件一次，只记录 (fid, ts, 行字节偏移)，不解析载荷矩阵。
pub fn index_file(path: &str) -> Result<AscIndex, AscError> {
    let bytes = std::fs::read(path).map_err(|e| AscError::Io(e.to_string()))?;
    let n = bytes.len();
    let mut cur = 0usize;
    let mut fids: Vec<i64> = Vec::new();
    let mut ts_all: Vec<f64> = Vec::new();
    let mut pos_all: Vec<u64> = Vec::new();
    while cur < n {
        let line_end = match memchr(b'\n', &bytes[cur..]) {
            Some(off) => cur + off,
            None => n,
        };
        let line = &bytes[cur..line_end];
        let start = cur;
        cur = if line_end >= n { n + 1 } else { line_end + 1 };
        if let Some(pl) = parse_line(line) {
            fids.push(pl.fid);
            ts_all.push(pl.ts);
            pos_all.push(start as u64);
        }
    }
    let count = fids.len();
    if count == 0 {
        return Err(AscError::NoFrames);
    }
    let mut order: Vec<u32> = (0..count as u32).collect();
    order.sort_by_key(|&i| fids[i as usize]);
    let mut sorted_fid = Vec::with_capacity(count);
    let mut sorted_ts = Vec::with_capacity(count);
    let mut f_pos = Vec::with_capacity(count);
    for &oi in &order {
        let i = oi as usize;
        sorted_fid.push(fids[i]);
        sorted_ts.push(ts_all[i]);
        f_pos.push(pos_all[i]);
    }
    let mut s_fid = Vec::new();
    let mut s_start = Vec::new();
    let mut s_count = Vec::new();
    let mut s_tmin = Vec::new();
    let mut s_tmax = Vec::new();
    let mut i = 0usize;
    while i < count {
        let fid = sorted_fid[i];
        let st = i;
        let mut tmin = f64::INFINITY;
        let mut tmax = f64::NEG_INFINITY;
        while i < count && sorted_fid[i] == fid {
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
    Ok(AscIndex {
        s_fid,
        s_start,
        s_count,
        s_tmin,
        s_tmax,
        f_pos,
    })
}

/// 按行偏移只取这些行的帧（读整份字节但只解析目标行）。
pub fn read_at(path: &str, offsets: &[u64]) -> Result<Frames, AscError> {
    let bytes = std::fs::read(path).map_err(|e| AscError::Io(e.to_string()))?;
    let n = bytes.len();
    let mut out = Frames::with_capacity(offsets.len());
    for &off in offsets {
        let start = off as usize;
        if start >= n {
            continue;
        }
        let line_end = match memchr(b'\n', &bytes[start..]) {
            Some(o) => start + o,
            None => n,
        };
        let line = &bytes[start..line_end];
        if let Some(pl) = parse_line(line) {
            out.fids.push(pl.fid);
            out.ts.push(pl.ts);
            out.data.extend_from_slice(&pl.payload);
            out.lens.push(pl.dlen as i64);
        }
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// 非经典帧快速预检：等价于 Python 的 _reject_unsupported（base dec / CANFD /
// 远程帧 / 非数据帧方向行），纯字节扫描 166MB 预计 <0.1s，替代正则 9.5s。
// ---------------------------------------------------------------------------

#[inline]
fn is_word_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

#[inline]
fn boundary(next: Option<&u8>) -> bool {
    match next {
        None => true,
        Some(&b) => !is_word_byte(b),
    }
}

#[inline]
fn skip_digits(s: &[u8], mut p: usize) -> usize {
    while p < s.len() && s[p].is_ascii_digit() {
        p += 1;
    }
    p
}

#[inline]
fn skip_spstab(s: &[u8], mut p: usize) -> usize {
    while p < s.len() && (s[p] == b' ' || s[p] == b'\t') {
        p += 1;
    }
    p
}

#[inline]
fn skip_word(s: &[u8], mut p: usize) -> usize {
    while p < s.len() && is_word_byte(s[p]) {
        p += 1;
    }
    p
}

#[inline]
fn skip_nonspace(s: &[u8], mut p: usize) -> usize {
    while p < s.len() && !s[p].is_ascii_whitespace() {
        p += 1;
    }
    p
}

fn snippet(line: &[u8]) -> String {
    let end = line.len().min(240);
    let s = String::from_utf8_lossy(&line[..end]);
    s.trim().chars().take(80).collect()
}

/// 返回 None 表示可走快速路径；Some("dec") 表示 base dec；Some(片段) 表示非经典帧。
pub fn check_unsupported(text: &str) -> Option<String> {
    let bytes = text.as_bytes();
    // base dec：只看前 4096 字节，按行检查（大小写不敏感）。
    let head_end = bytes.len().min(4096);
    for raw_line in bytes[..head_end].split(|&b| b == b'\n') {
        let line = raw_line.strip_suffix(b"\r").unwrap_or(raw_line);
        let s = &line[skip_spstab(line, 0)..];
        if s.len() >= 4 && s[..4].eq_ignore_ascii_case(b"base") {
            let p = skip_spstab(s, 4);
            if p > 4
                && p + 3 <= s.len()
                && s[p..p + 3].eq_ignore_ascii_case(b"dec")
                && boundary(s.get(p + 3))
            {
                return Some("dec".to_string());
            }
        }
    }
    for raw_line in bytes.split(|&b| b == b'\n') {
        let line = raw_line.strip_suffix(b"\r").unwrap_or(raw_line);
        let s = &line[skip_spstab(line, 0)..];
        if s.is_empty() {
            continue;
        }
        // 时间戳 \d+\.\d+
        let p = skip_digits(s, 0);
        if p == 0 || s.get(p) != Some(&b'.') {
            continue;
        }
        let q = skip_digits(s, p + 1);
        if q == p + 1 {
            continue;
        }
        let r = skip_spstab(s, q);
        if r == q {
            continue;
        }
        let rest = &s[r..];
        // 分支 1: CANFD\b
        if rest.starts_with(b"CANFD") && boundary(rest.get(5)) {
            return Some(snippet(s));
        }
        // 分支 2: \d+[ 	]+\S+[ 	]+r\b
        let a = skip_digits(rest, 0);
        if a > 0 {
            let b = skip_spstab(rest, a);
            if b > a {
                let c = skip_nonspace(rest, b);
                if c > b {
                    let d = skip_spstab(rest, c);
                    if d > c && rest.get(d) == Some(&b'r') && boundary(rest.get(d + 1)) {
                        return Some(snippet(s));
                    }
                }
            }
        }
        // 分支 3: \d+[ 	]+\w+[ 	]+(?:Tx|Rx|TxRq)\b[ 	]+(?![ 	]*d\b)
        let a = skip_digits(rest, 0);
        if a > 0 {
            let b = skip_spstab(rest, a);
            if b > a {
                let c = skip_word(rest, b);
                if c > b {
                    let d = skip_spstab(rest, c);
                    if d > c {
                        let dir_len = if rest[d..].starts_with(b"TxRq") && boundary(rest.get(d + 4)) {
                            Some(4usize)
                        } else if rest[d..].starts_with(b"Tx") && boundary(rest.get(d + 2)) {
                            Some(2)
                        } else if rest[d..].starts_with(b"Rx") && boundary(rest.get(d + 2)) {
                            Some(2)
                        } else {
                            None
                        };
                        if let Some(dl) = dir_len {
                            let e = d + dl;
                            let f = skip_spstab(rest, e);
                            if f > e {
                                let g = skip_spstab(rest, f);
                                let is_data = rest.get(g) == Some(&b'd') && boundary(rest.get(g + 1));
                                if !is_data {
                                    return Some(snippet(s));
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    None
}

/// 按 fid 分桶后的帧与分组边界（span = fid, start, end, count, t_min, t_max）。
pub struct GroupedFrames {
    pub fids: Vec<i64>,
    pub ts: Vec<f64>,
    pub data: Vec<u8>,   // N * width，已按全局最大帧长裁剪
    pub lens: Vec<i64>,
    pub width: usize,
    pub spans: Vec<(i64, usize, usize, i64, f64, f64)>,
}

/// 解析 ASC 并直接按 fid 稳定分组，替代 Python 侧 argsort + reorder_frames。
pub fn parse_grouped(text: &[u8]) -> Result<GroupedFrames, AscError> {
    let f = parse_asc(text)?;
    let n = f.fids.len();
    let width = f.lens.iter().copied().max().unwrap_or(0) as usize;
    let mut order: Vec<usize> = (0..n).collect();
    order.sort_by_key(|&i| f.fids[i]); // 稳定：同 fid 内保持文件时间顺序

    let mut g = GroupedFrames {
        fids: Vec::with_capacity(n),
        ts: Vec::with_capacity(n),
        data: Vec::with_capacity(n * width),
        lens: Vec::with_capacity(n),
        width,
        spans: Vec::new(),
    };
    let mut i = 0usize;
    while i < n {
        let fid = f.fids[order[i]];
        let start = i;
        let mut t_min = f64::INFINITY;
        let mut t_max = f64::NEG_INFINITY;
        while i < n && f.fids[order[i]] == fid {
            let idx = order[i];
            let t = f.ts[idx];
            if t < t_min { t_min = t; }
            if t > t_max { t_max = t; }
            g.fids.push(fid);
            g.ts.push(t);
            g.lens.push(f.lens[idx]);
            let src = idx * MAX_DATA_LEN;
            g.data.extend_from_slice(&f.data[src..src + width]);
            i += 1;
        }
        g.spans.push((fid, start, i, (i - start) as i64, t_min, t_max));
    }
    Ok(g)
}
