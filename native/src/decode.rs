//! 单信号批量解码内核：按报文去重后的唯一帧矩阵，一次算出一列信号值。
//!
//! 语义与 cantools `decode_data` + `raw_to_scaled`（decode_choices=False,
//! scaling=True, allow_truncated=False, allow_excess=True）保持逐值一致：
//! - 帧有效长度 < 报文长度 → NaN（对应 cantools DecodeError → 该帧记 NaN）；
//! - 帧长度超出报文长度时只看前 `msg_len` 字节；
//! - 整型原始值支持 2 的补码有符号 / 无符号，位序支持 Intel(LE) 与 Motorola(BE)；
//! - 浮点信号按 IEEE-754 位模式还原 f32/f64；
//! - 缩放：整系数时先做精确整数运算再转 f64（与 Python int 运算后 float() 一致），
//!   否则按 f64 乘加（与 cantools LinearConversion.raw_to_scaled 一致）。
//!
//! 复用型报文（multiplexed / container）不走本内核，由 Python 侧回退 cantools。

#[derive(Clone, Copy, Debug)]
pub struct SignalSpec {
    /// Intel: 起始位（字节*8+位，LSB0）；Motorola: 网络位号（MSB0 顺序）
    pub bit_offset: usize,
    pub bit_length: usize,
    pub big_endian: bool,
    pub signed: bool,
    pub is_float: bool,
    /// scale 与 offset 均为整数且可精确放进 i128 时用整数运算再转 f64
    pub integral_scale: bool,
    pub scale: f64,
    pub offset: f64,
}

/// 从一行报文负载中提取 `bit_length` 位原始位模式（右对齐无符号整数）。
///
/// 最多跨越 9 个字节（位偏移余数 ≤7，位长 ≤64），用 72 位窗口一次取完，
/// 不逐位循环。
#[inline]
fn extract(row: &[u8], msg_len: usize, bit_offset: usize, bit_len: usize, big_endian: bool) -> u128 {
    let b0 = bit_offset / 8;
    let r = bit_offset % 8;
    let mut buf = [0u8; 9];
    let avail = msg_len.min(row.len());
    if b0 < avail {
        let end = (b0 + 9).min(avail);
        buf[..end - b0].copy_from_slice(&row[b0..end]);
    }
    let mask: u128 = if bit_len >= 128 {
        u128::MAX
    } else {
        (1u128 << bit_len) - 1
    };
    if big_endian {
        let mut acc: u128 = 0;
        for b in buf {
            acc = (acc << 8) | (b as u128);
        }
        // 72 位窗口里，从最高位起第 r 位开始的 bit_len 位
        let shift = 72 - r - bit_len;
        (acc >> shift) & mask
    } else {
        let mut acc: u128 = 0;
        for (k, b) in buf.iter().enumerate() {
            acc |= (*b as u128) << (8 * k);
        }
        (acc >> r) & mask
    }
}

/// 解码一列信号值。`payloads` 为 C 连续 (N × row_width) 字节矩阵。
pub fn decode_column(
    payloads: &[u8],
    row_width: usize,
    lengths: &[i64],
    msg_len: usize,
    spec: &SignalSpec,
) -> Vec<f64> {
    let n = lengths.len();
    let mut out = vec![f64::NAN; n];
    if row_width == 0 || msg_len == 0 || n == 0 {
        return out;
    }
    if spec.bit_length == 0 || spec.bit_length > 64 || payloads.len() < n * row_width {
        return out;
    }
    // 位域必须落在报文长度内，否则 cantools 的 bitstruct 会报错 → 全部 NaN
    let msg_bits = msg_len * 8;
    if spec.bit_offset.saturating_add(spec.bit_length) > msg_bits {
        return out;
    }

    let integral_bounds_ok = spec.integral_scale
        && spec.scale.is_finite()
        && spec.offset.is_finite()
        && spec.scale.abs() < 1e15
        && spec.offset.abs() < 1e15;
    let sc_i = if integral_bounds_ok { spec.scale as i128 } else { 0 };
    let of_i = if integral_bounds_ok { spec.offset as i128 } else { 0 };

    for i in 0..n {
        if lengths[i] < msg_len as i64 {
            continue; // 截断帧：cantools DecodeError → NaN
        }
        let start = i * row_width;
        let row = &payloads[start..start + row_width];
        let raw = extract(row, msg_len, spec.bit_offset, spec.bit_length, spec.big_endian);
        let val = if spec.is_float {
            let raw_f = match spec.bit_length {
                32 => f32::from_bits(raw as u32) as f64,
                64 => f64::from_bits(raw as u64),
                _ => f64::NAN,
            };
            raw_f * spec.scale + spec.offset
        } else if spec.signed {
            let sv: i128 = if (raw >> (spec.bit_length - 1)) & 1 == 1 {
                raw as i128 - (1i128 << spec.bit_length)
            } else {
                raw as i128
            };
            if integral_bounds_ok {
                (sv * sc_i + of_i) as f64
            } else {
                (sv as f64) * spec.scale + spec.offset
            }
        } else if integral_bounds_ok {
            ((raw as i128) * sc_i + of_i) as f64
        } else {
            (raw as f64) * spec.scale + spec.offset
        };
        out[i] = val;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extract_le_basic() {
        let row = [0x12u8, 0x34, 0x56, 0x78];
        assert_eq!(extract(&row, 4, 0, 8, false), 0x12);
        assert_eq!(extract(&row, 4, 8, 8, false), 0x34);
        assert_eq!(extract(&row, 4, 4, 8, false), 0x41);
        assert_eq!(extract(&row, 4, 0, 16, false), 0x3412);
    }

    #[test]
    fn extract_be_basic() {
        let row = [0x12u8, 0x34, 0x56, 0x78];
        // Motorola 起始位 7 = 字节0 bit7（MSB），8 位 → 0x12
        assert_eq!(extract(&row, 4, 7, 8, true), 0x12);
        assert_eq!(extract(&row, 4, 15, 8, true), 0x34);
        assert_eq!(extract(&row, 4, 7, 16, true), 0x1234);
        assert_eq!(extract(&row, 4, 3, 8, true), 0x23);
    }

    #[test]
    fn signed_and_scale() {
        let row = [0xFEu8, 0x00];
        let spec = SignalSpec {
            bit_offset: 0,
            bit_length: 8,
            big_endian: false,
            signed: true,
            is_float: false,
            integral_scale: false,
            scale: 0.5,
            offset: 0.0,
        };
        // 0xFE 有符号 = -2；scale 0.5 非整数 → f64 路径 -2*0.5 = -1
        let out = decode_column(&row, 2, &[2], 2, &spec);
        assert_eq!(out[0], -1.0);
    }

    #[test]
    fn truncated_frame_is_nan() {
        let row = [0x01u8, 0x02];
        let spec = SignalSpec {
            bit_offset: 0,
            bit_length: 8,
            big_endian: false,
            signed: false,
            is_float: false,
            integral_scale: true,
            scale: 1.0,
            offset: 0.0,
        };
        let out = decode_column(&row, 2, &[1, 2], 2, &spec);
        assert!(out[0].is_nan());
        assert_eq!(out[1], 1.0);
    }
}
