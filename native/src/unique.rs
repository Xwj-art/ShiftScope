//! 报文帧负载去重内核：一次扫描把逐帧负载归并为唯一帧。
//!
//! 与 Python 版（掩码补齐 + lexsort + 相邻比较）语义一致：
//! - 每行有效字节为前 `min(lens[i], width)` 字节，其余按 0 参与比较；
//! - 相同负载的行归入同一唯一帧，`uniq_lens` 取组内最大长度；
//! - 唯一帧矩阵行内容是该组代表帧的有效字节（其余为 0）。
//! 分组顺序不保证字典序（只要求 loc 与矩阵行一一对应），解码展开结果相同。

pub struct UniqueResult {
    pub loc: Vec<i64>,
    pub lens: Vec<i64>,
    pub matrix: Vec<u8>,
    pub width: usize,
}

#[inline]
fn hash_row(row: &[u8], len: usize, width: usize) -> u64 {
    let mut h: u64 = 0xcbf29ce484222325;
    let full = len.min(width);
    let mut j = 0usize;
    while j + 8 <= full {
        let mut buf = [0u8; 8];
        buf.copy_from_slice(&row[j..j + 8]);
        let v = u64::from_le_bytes(buf);
        h ^= v;
        h = h.wrapping_mul(0x9E3779B97F4A7C15).rotate_left(27);
        j += 8;
    }
    while j < width {
        let b = if j < len { row[j] } else { 0 };
        h ^= b as u64;
        h = h.wrapping_mul(0x100000001b3);
        j += 1;
    }
    h ^= h >> 33;
    h = h.wrapping_mul(0xff51afd7ed558ccd);
    h ^= h >> 33;
    h
}

#[inline]
fn rows_equal(a: &[u8], alen: usize, b: &[u8], blen: usize, width: usize) -> bool {
    let am = alen.min(width);
    let bm = blen.min(width);
    let common = am.min(bm);
    if a[..common] != b[..common] {
        return false;
    }
    if am > bm {
        a[bm..am].iter().all(|&x| x == 0)
    } else if bm > am {
        b[am..bm].iter().all(|&x| x == 0)
    } else {
        true
    }
}

pub fn unique_frames(data: &[u8], row_width: usize, lens: &[i64], width: usize) -> UniqueResult {
    let n = lens.len();
    if n == 0 || width == 0 {
        return UniqueResult {
            loc: vec![0; n],
            lens: Vec::new(),
            matrix: Vec::new(),
            width,
        };
    }
    let mut items: Vec<(u64, usize)> = Vec::with_capacity(n);
    for (i, &raw_len) in lens.iter().enumerate() {
        let len = if raw_len < 0 { 0 } else { raw_len as usize };
        let start = i * row_width;
        let row = &data[start..start + width];
        items.push((hash_row(row, len, width), i));
    }
    items.sort_unstable_by_key(|&(h, _)| h);

    let mut loc = vec![0i64; n];
    let mut reps: Vec<usize> = Vec::new();
    let mut uniq_lens: Vec<i64> = Vec::new();
    let mut i = 0usize;
    while i < n {
        let h = items[i].0;
        let mut j = i + 1;
        while j < n && items[j].0 == h {
            j += 1;
        }
        let bucket_start = reps.len();
        for k in i..j {
            let idx = items[k].1;
            let raw_len = lens[idx];
            let len = if raw_len < 0 { 0 } else { raw_len as usize };
            let row = &data[idx * row_width..idx * row_width + width];
            let mut found: i64 = -1;
            for g in bucket_start..reps.len() {
                let rep = reps[g];
                let rep_raw = lens[rep];
                let rep_len = if rep_raw < 0 { 0 } else { rep_raw as usize };
                let rep_row = &data[rep * row_width..rep * row_width + width];
                if rows_equal(row, len, rep_row, rep_len, width) {
                    found = g as i64;
                    if raw_len > uniq_lens[g] {
                        uniq_lens[g] = raw_len;
                    }
                    break;
                }
            }
            if found < 0 {
                found = reps.len() as i64;
                reps.push(idx);
                uniq_lens.push(raw_len);
            }
            loc[idx] = found;
        }
        i = j;
    }

    let u = reps.len();
    let mut matrix = vec![0u8; u * width];
    for (g, &rep) in reps.iter().enumerate() {
        let raw_len = lens[rep];
        let len = if raw_len < 0 {
            0
        } else {
            (raw_len as usize).min(width)
        };
        let src = &data[rep * row_width..rep * row_width + len];
        matrix[g * width..g * width + len].copy_from_slice(src);
    }
    UniqueResult {
        loc,
        lens: uniq_lens,
        matrix,
        width,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn groups_masked_rows() {
        // 3 rows, width 2; row0 [1,x] len1 -> [1,0]; row1 [1,0] len2 -> [1,0] 同组；
        // row2 [2,3] len2 新组
        let data = [1u8, 9, 1, 0, 2, 3];
        let lens = [1i64, 2, 2];
        let r = unique_frames(&data, 2, &lens, 2);
        assert_eq!(r.loc.len(), 3);
        assert_eq!(r.loc[0], r.loc[1]);
        assert_ne!(r.loc[0], r.loc[2]);
        assert_eq!(r.lens.len(), 2);
        assert!(r.lens.contains(&2));
        assert_eq!(r.matrix.len(), 4);
    }
}
