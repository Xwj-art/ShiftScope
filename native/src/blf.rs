//! BLF 帧扫描（原 `_blf_fast_c.c` 的 Rust 版本）。
//!
//! 接收已解压的容器字节串，一次性扫描全部 LOBJ 对象，输出
//! `(fids: int64[], timestamps: float64[], datas: uint8[N,64], lengths: int64[])`。
//! 与 `blf_fast.py` 的 numpy 向量化实现语义完全一致（已全量比对 887481 帧）。
//! 不在本层做 zlib 解压：解压交由 Python 标准库，避免 Windows 分发额外 DLL。

use memchr::memchr;

pub const MAX_DATA_LEN: usize = 64;
const OBJ_BASE_SIZE: usize = 16;

const OT_CAN_MESSAGE: u32 = 1;
const OT_CAN_ERROR_EXT: u32 = 73;
const OT_CAN_MESSAGE2: u32 = 86;
const OT_CAN_FD_MESSAGE: u32 = 100;
const OT_CAN_FD_MESSAGE64: u32 = 101;
const EXT_ID_MASK: u32 = 0x1FFF_FFFF;

#[derive(Debug)]
pub enum BlfError {
    NoFrames,
    CountCheck { found: usize, expected: i64 },
}

pub struct Frames {
    pub fids: Vec<i64>,
    pub ts: Vec<f64>,
    pub data: Vec<u8>,
    pub lens: Vec<i64>,
}

impl Frames {
    pub(crate) fn with_capacity(cap: usize) -> Self {
        Frames {
            fids: Vec::with_capacity(cap),
            ts: Vec::with_capacity(cap),
            data: Vec::with_capacity(cap.saturating_mul(MAX_DATA_LEN)),
            lens: Vec::with_capacity(cap),
        }
    }

    #[inline]
    pub(crate) fn push(&mut self, fid: i64, t: f64, payload: [u8; MAX_DATA_LEN], len: usize) {
        self.fids.push(fid);
        self.ts.push(t);
        self.data.extend_from_slice(&payload);
        self.lens.push(len as i64);
    }

    pub(crate) fn len(&self) -> usize {
        self.fids.len()
    }
}

#[inline]
fn rd16(a: &[u8], i: usize) -> u16 {
    u16::from_le_bytes([a[i], a[i + 1]])
}
#[inline]
fn rd32(a: &[u8], i: usize) -> u32 {
    u32::from_le_bytes([a[i], a[i + 1], a[i + 2], a[i + 3]])
}
#[inline]
fn rd64(a: &[u8], i: usize) -> u64 {
    u64::from_le_bytes([
        a[i],
        a[i + 1],
        a[i + 2],
        a[i + 3],
        a[i + 4],
        a[i + 5],
        a[i + 6],
        a[i + 7],
    ])
}

#[inline]
fn supported_type(t: u32) -> bool {
    matches!(
        t,
        OT_CAN_MESSAGE
            | OT_CAN_MESSAGE2
            | OT_CAN_ERROR_EXT
            | OT_CAN_FD_MESSAGE
            | OT_CAN_FD_MESSAGE64
    )
}

/// 单帧解析结果（全量解析与索引定位两条路径共用同一套位定义，保证逐值一致）。
pub(crate) struct ParsedFrame {
    pub fid: i64,
    pub ts: f64,
    pub payload: [u8; MAX_DATA_LEN],
    pub dlen: usize,
}

/// 尝试把 `arr[p..]` 处的 LOBJ 当作受支持的 CAN 帧解析；不是帧返回 None。
pub(crate) fn parse_frame_at(arr: &[u8], p: usize, start: f64) -> Option<ParsedFrame> {
    let n = arr.len();
    if p + OBJ_BASE_SIZE > n || &arr[p..p + 4] != b"LOBJ" {
        return None;
    }
    let hsize = rd16(arr, p + 4) as usize;
    let hver = rd16(arr, p + 6);
    let objsz = rd32(arr, p + 8) as usize;
    let otype = rd32(arr, p + 12);

    if hsize < 16
        || hsize > 128
        || (hver != 1 && hver != 2)
        || objsz > n - p
        || !supported_type(otype)
    {
        return None;
    }

    // flags: v1 低 2 字节，v2 低 1 字节；timestamp 固定在 +24
    let flags: u64 = if hver == 1 {
        rd16(arr, p + 16) as u64
    } else {
        arr[p + 16] as u64
    };
    let raw_ts = rd64(arr, p + 24);
    let ts = start
        + if flags == 1 {
            (raw_ts as f64) * 1e-5
        } else {
            (raw_ts as f64) * 1e-9
        };

    // CAN_ERROR_EXT 在 numpy 实现里 cid/dlen 均为 0，保持同语义
    let mut cid: u32 = 0;
    let doff: usize;
    let mut dlen: usize = 0;
    if otype == OT_CAN_MESSAGE || otype == OT_CAN_MESSAGE2 || otype == OT_CAN_FD_MESSAGE {
        let o = p + hsize + 5;
        if o + 4 <= n {
            cid = rd32(arr, o);
        }
        let dl_pos = p + hsize + if otype == OT_CAN_FD_MESSAGE { 6 } else { 4 };
        if dl_pos < n {
            dlen = arr[dl_pos] as usize;
        }
        doff = p + hsize + 9;
    } else if otype == OT_CAN_FD_MESSAGE64 {
        let o = p + hsize + 4;
        if o + 4 <= n {
            cid = rd32(arr, o);
        }
        let d2 = p + hsize + 2;
        let de = p + hsize + 35;
        if d2 < n {
            dlen = arr[d2] as usize;
        }
        if de < n && arr[de] != 0 && (arr[de] as usize) < dlen {
            dlen = arr[de] as usize;
        }
        doff = p + hsize + 40;
    } else {
        doff = 0;
    }

    let mut payload = [0u8; MAX_DATA_LEN];
    let last = n - 1;
    for c in 0..MAX_DATA_LEN {
        let idx = doff + c;
        let v = arr[if idx < n { idx } else { last }];
        if c < dlen {
            payload[c] = v;
        }
    }
    Some(ParsedFrame {
        fid: (cid & EXT_ID_MASK) as i64,
        ts,
        payload,
        dlen,
    })
}

/// 扫描单个容器（已解压字节）。
pub(crate) fn scan_container(f: &mut Frames, arr: &[u8], start: f64) {
    let n = arr.len();
    let mut pos = 0usize;
    while n >= 4 && pos <= n - 4 {
        let q = match memchr(b'L', &arr[pos..]) {
            Some(off) => pos + off,
            None => break,
        };
        let p = q;
        if p + OBJ_BASE_SIZE > n {
            pos = p + 1;
            continue;
        }
        if let Some(fr) = parse_frame_at(arr, p, start) {
            f.push(fr.fid, fr.ts, fr.payload, fr.dlen);
            pos = p + 4; // 后续对象从当前 sig 之后继续找
        } else {
            pos = p + 1;
        }
    }
}

/// 索引扫描产出：只记录 (fid, ts, 帧在解压容器内的字节偏移)，不复制载荷。
pub struct IndexFrames {
    pub fids: Vec<i64>,
    pub ts: Vec<f64>,
    pub inner: Vec<u32>,
}

impl IndexFrames {
    pub(crate) fn with_capacity(cap: usize) -> Self {
        IndexFrames {
            fids: Vec::with_capacity(cap),
            ts: Vec::with_capacity(cap),
            inner: Vec::with_capacity(cap),
        }
    }
}

/// 扫描容器并记录每帧的偏移（字节偏移指向该帧 LOBJ 起点）。
pub(crate) fn scan_container_refs(out: &mut IndexFrames, arr: &[u8], start: f64) {
    let n = arr.len();
    let mut pos = 0usize;
    while n >= 4 && pos <= n - 4 {
        let q = match memchr(b'L', &arr[pos..]) {
            Some(off) => pos + off,
            None => break,
        };
        let p = q;
        if p + OBJ_BASE_SIZE > n {
            pos = p + 1;
            continue;
        }
        if let Some(fr) = parse_frame_at(arr, p, start) {
            out.fids.push(fr.fid);
            out.ts.push(fr.ts);
            out.inner.push(p as u32);
            pos = p + 4;
        } else {
            pos = p + 1;
        }
    }
}

/// 解析全部容器。语义与原 C 扩展一致。
pub fn scan_containers(containers: &[&[u8]], start: f64, object_count: i64) -> Result<Frames, BlfError> {
    let ncont = containers.len();
    // 预分配：object_count 是文件头声明的对象总数（帧数 ≤ 对象数），
    // 上限 400 万避免损坏文件头造成巨量分配。
    let est = if object_count > 0 {
        (object_count as usize).clamp(1024, 4_000_000)
    } else {
        8192
    };
    let mut f = Frames::with_capacity(est);
    for arr in containers {
        if arr.len() < 16 {
            continue;
        }
        scan_container(&mut f, arr, start);
    }
    if f.len() == 0 {
        return Err(BlfError::NoFrames);
    }
    // 与 numpy 版一致的宽松校验：损坏容器跳过时帧数会偏少
    let tolerance = (ncont as i64 * 2).max(10);
    if object_count > 0 && (f.len() as i64) + tolerance < object_count {
        return Err(BlfError::CountCheck {
            found: f.len(),
            expected: object_count,
        });
    }
    Ok(f)
}
