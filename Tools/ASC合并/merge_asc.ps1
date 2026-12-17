# ============================================================================
#  合并 CANoe 日志：把选定的日志文件按列表顺序合并为一个连续文件
#    · 文本日志（.asc / .log / .dat / .trc）：按行首时间戳衔接，输出 merged.asc
#    · 二进制日志（.blf）：解析 BLF 容器与对象、重写时间戳，输出 merged.blf
#    · 工具箱调用：merge_asc.ps1 -Dir <文件夹> -ListFile <选中文件列表.txt>
#    · 直接调用  ：merge_asc.ps1 -Dir "D:\logs" [-OutFile "..."]
#                  （不传 -ListFile 时合并文件夹内全部受支持的日志文件）
#    · 文本日志可选：-ChunkSec / -ChunkLines 把结果再切成更小的 ASC（命令行使用）
# ============================================================================
param(
    [string]$Dir = '',
    [string]$OutFile = '',
    [string]$ListFile = '',
    [double]$GapMs = 0,
    [double]$ChunkSec = 0,
    [long]$ChunkLines = 0,
    [switch]$NoSeamMark
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$inv = [System.Globalization.CultureInfo]::InvariantCulture
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$utf8Bom = New-Object System.Text.UTF8Encoding($true)

if ([string]::IsNullOrWhiteSpace($Dir)) { $Dir = (Get-Location).Path }
if (-not (Test-Path -LiteralPath $Dir)) { Write-Host ('目录不存在: ' + $Dir) -ForegroundColor Red; exit 1 }
$Dir = (Resolve-Path -LiteralPath $Dir).Path

$textExts = @('.asc', '.log', '.dat', '.trc')
$blfExt = '.blf'
$excludeRe = '^merged.*\.(asc|blf)$'

# ---- 收集待合并文件（按列表顺序） ------------------------------------------
$candidates = New-Object 'System.Collections.Generic.List[System.IO.FileInfo]'
if (-not [string]::IsNullOrWhiteSpace($ListFile)) {
    if (-not (Test-Path -LiteralPath $ListFile -PathType Leaf)) {
        Write-Host ('找不到文件列表: ' + $ListFile) -ForegroundColor Red
        exit 1
    }
    $names = @(Get-Content -LiteralPath $ListFile -Encoding Unicode | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })
    foreach ($name in $names) {
        $p = $name
        if (-not [System.IO.Path]::IsPathRooted($p)) { $p = Join-Path $Dir $p }
        if (-not (Test-Path -LiteralPath $p -PathType Leaf)) {
            Write-Host ('跳过（文件不存在）: ' + $name) -ForegroundColor Yellow
            continue
        }
        $fi = Get-Item -LiteralPath $p
        if ($fi.Name -match $excludeRe) { continue }
        $candidates.Add($fi)
    }
} else {
    $all = @(Get-ChildItem -LiteralPath $Dir -File -ErrorAction SilentlyContinue |
        Where-Object {
            $ext = $_.Extension.ToLowerInvariant()
            ($textExts -contains $ext -or $ext -eq $blfExt) -and ($_.Name -notmatch $excludeRe)
        } | Sort-Object Name)
    foreach ($f in $all) { $candidates.Add($f) }
}
if ($candidates.Count -eq 0) {
    Write-Host '没有可合并的日志文件（支持 .asc/.log/.dat/.trc 与 .blf）。' -ForegroundColor Yellow
    exit 0
}

$blfCount = 0
foreach ($f in $candidates) { if ($f.Extension.ToLowerInvariant() -eq $blfExt) { $blfCount++ } }
$textCount = $candidates.Count - $blfCount
if ($blfCount -gt 0 -and $textCount -gt 0) {
    Write-Host '不能同时合并 .blf 与文本日志，请分开勾选后再试。' -ForegroundColor Red
    exit 1
}
$isBlf = ($blfCount -gt 0)
if ($isBlf) {
    $files = @($candidates | Where-Object { $_.Extension.ToLowerInvariant() -eq $blfExt })
} else {
    $files = @($candidates)
}

if ([string]::IsNullOrWhiteSpace($OutFile)) {
    if ($isBlf) { $OutFile = Join-Path $Dir 'merged.blf' } else { $OutFile = Join-Path $Dir 'merged.asc' }
} elseif (-not [System.IO.Path]::IsPathRooted($OutFile)) {
    $OutFile = Join-Path $Dir $OutFile
}
$OutFile = [System.IO.Path]::GetFullPath($OutFile)
$files = @($files | Where-Object { $_.FullName -ine $OutFile })
if ($files.Count -eq 0) {
    Write-Host '没有可合并的日志文件。' -ForegroundColor Yellow
    exit 0
}

$splitMode = ((-not $isBlf) -and ($ChunkSec -gt 0 -or $ChunkLines -gt 0))
Write-Host '============================================================'
Write-Host (' 目标目录: ' + $Dir)
Write-Host (' 合并模式: ' + $(if ($isBlf) { 'BLF 二进制日志' } else { '文本日志 (ASC)' }))
Write-Host (' 输出文件: ' + $OutFile)
Write-Host (' 待合并  : ' + $files.Count + ' 个文件')
if ($splitMode) {
    Write-Host (' 拆分模式: ChunkSec=' + $ChunkSec + 's  ChunkLines=' + $ChunkLines)
}
Write-Host '============================================================'

function Get-EncInfo {
    param([string]$Path)
    $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
    try {
        $buf = New-Object byte[] 65536
        $n = $fs.Read($buf, 0, 65536)
    } finally { $fs.Close() }
    $enc = $utf8NoBom; $name = 'UTF-8'
    if ($n -ge 3 -and $buf[0] -eq 0xEF -and $buf[1] -eq 0xBB -and $buf[2] -eq 0xBF) { $enc = $utf8Bom; $name = 'UTF-8-BOM' }
    elseif ($n -ge 2 -and $buf[0] -eq 0xFF -and $buf[1] -eq 0xFE) { $enc = [System.Text.Encoding]::Unicode; $name = 'UTF-16LE' }
    else {
        $isUtf8 = $true
        try { $null = (New-Object System.Text.UTF8Encoding -ArgumentList $false, $true).GetString($buf, 0, $n) } catch { $isUtf8 = $false }
        if (-not $isUtf8) { try { $enc = [System.Text.Encoding]::GetEncoding(936); $name = 'GBK' } catch { } }
    }
    return @{ Enc = $name; EncObj = $enc }
}

$coreSrc = @'
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Text;

public class MergeStat {
    public int Files;
    public long Lines;
    public double TotalSec;
    public int Parts;
    public double[] Durations;
    public double[] Offsets;
    public double[] RawMin;
    public double[] RawMax;
    public List<string> PartFiles = new List<string>();
    public List<double> PartDur = new List<double>();
    public List<long> PartLines = new List<long>();
}
public static class AscMerger {
    static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
    static bool TryTs(string line, out double ts, out int end) {
        ts = 0.0; end = 0;
        int i = 0, n = line.Length;
        while (i < n && (line[i] == ' ' || line[i] == '\t')) i++;
        bool digit = false;
        double val = 0.0;
        while (i < n && line[i] >= '0' && line[i] <= '9') { val = val * 10.0 + (line[i] - '0'); i++; digit = true; }
        if (!digit) return false;
        if (i < n && line[i] == '.') {
            i++;
            double f = 0.0, div = 1.0; bool fd = false;
            while (i < n && line[i] >= '0' && line[i] <= '9') { f = f * 10.0 + (line[i] - '0'); div *= 10.0; i++; fd = true; }
            if (fd) val += f / div;
        }
        if (i < n && line[i] != ' ' && line[i] != '\t') return false;
        ts = val; end = i; return true;
    }
    static void ScanFile(string path, Encoding enc, out int firstTs, out int lastTs, out double minTs, out double maxTs) {
        firstTs = -1; lastTs = -1; minTs = double.MaxValue; maxTs = double.MinValue;
        int idx = 0;
        using (StreamReader sr = new StreamReader(path, enc, true, 1048576)) {
            string line;
            while ((line = sr.ReadLine()) != null) {
                idx++;
                double ts; int e;
                if (TryTs(line, out ts, out e)) {
                    if (firstTs < 0) firstTs = idx;
                    lastTs = idx;
                    if (ts < minTs) minTs = ts;
                    if (ts > maxTs) maxTs = ts;
                }
            }
        }
        if (firstTs < 0) { minTs = 0.0; maxTs = 0.0; }
    }
    static string PartPath(string outPath, int partNo) {
        string dir = Path.GetDirectoryName(outPath);
        string baseName = Path.GetFileNameWithoutExtension(outPath);
        string ext = Path.GetExtension(outPath);
        if (string.IsNullOrEmpty(ext)) ext = ".asc";
        return Path.Combine(dir, baseName + "_part" + partNo.ToString("000") + ext);
    }
    public static MergeStat Run(List<string> files, Encoding[] encs, string outPath, double gapMs, Encoding outEnc,
        double chunkSec, long chunkLines, bool seamMark) {
        int n = files.Count;
        MergeStat st = new MergeStat();
        st.Files = n;
        st.Durations = new double[n];
        st.Offsets = new double[n];
        st.RawMin = new double[n];
        st.RawMax = new double[n];
        int[] first = new int[n], last = new int[n];
        double[] maxTs = new double[n], minTs = new double[n];
        for (int i = 0; i < n; i++) {
            ScanFile(files[i], encs[i], out first[i], out last[i], out minTs[i], out maxTs[i]);
            if (first[i] < 0) throw new Exception("文件中没有找到带时间戳的数据行: " + files[i]);
        }
        bool split = (chunkSec > 0.0 || chunkLines > 0);

        // 读取第一个文件的文件头 / 最后一个文件的结尾
        List<string> header = new List<string>();
        using (StreamReader sr = new StreamReader(files[0], encs[0], true, 1048576)) {
            for (int k = 1; k < first[0]; k++) { string l = sr.ReadLine(); if (l != null) header.Add(l); }
        }
        List<string> footer = new List<string>();
        using (StreamReader sr = new StreamReader(files[n - 1], encs[n - 1], true, 1048576)) {
            int k = 0; string l;
            while ((l = sr.ReadLine()) != null) {
                k++;
                if (k > last[n - 1]) footer.Add(l);
            }
        }

        StreamWriter sw = null;
        string tempBase = Path.Combine(Path.GetDirectoryName(outPath), "__asc_tmp_" + Path.GetFileNameWithoutExtension(outPath));
        double chunkBase = 0.0;
        long chunkCnt = 0;
        double chunkLast = 0.0;
        int partNo = 0;
        long totalLines = 0;

        Action closeChunk = delegate {
            if (sw == null) return;
            for (int fi = 0; fi < footer.Count; fi++) sw.WriteLine(footer[fi]);
            sw.Flush(); sw.Dispose(); sw = null;
            st.PartDur.Add(chunkLast - chunkBase);
            st.PartLines.Add(chunkCnt);
        };
        Action<double, long> openChunk = delegate(double baseTs, long lineNo) {
            partNo++;
            string path = tempBase + "_part" + partNo.ToString("000") + Path.GetExtension(outPath);
            sw = new StreamWriter(path, false, outEnc, 1048576);
            for (int hi = 0; hi < header.Count; hi++) sw.WriteLine(header[hi]);
            st.PartFiles.Add(path);
            chunkBase = baseTs;
            chunkCnt = 0;
            chunkLast = baseTs;
        };

        double offset = 0.0;
        for (int i = 0; i < n; i++) {
            st.Durations[i] = maxTs[i] - minTs[i];
            st.Offsets[i] = offset;
            // 接缝标记：下游工具（Tep）据此清空沿用状态，避免跨文件假脉冲
            if (i > 0 && seamMark) {
                if (sw == null) { openChunk(offset, 0); }
                sw.WriteLine("// file: " + Path.GetFileName(files[i]));
            }
            st.RawMin[i] = minTs[i];
            st.RawMax[i] = maxTs[i];
            using (StreamReader sr = new StreamReader(files[i], encs[i], true, 1048576)) {
                string line; int idx = 0;
                while ((line = sr.ReadLine()) != null) {
                    idx++;
                    if (idx < first[i] || idx > last[i]) continue;
                    double ts; int e;
                    if (!TryTs(line, out ts, out e)) {
                        if (sw != null) sw.WriteLine(line);
                        continue;
                    }
                    double gts = ts - minTs[i] + offset;
                    if (sw == null) {
                        openChunk(gts, 0);
                    } else if (split) {
                        bool overTime = (chunkSec > 0.0 && (gts - chunkBase) >= chunkSec && chunkCnt > 0);
                        bool overLines = (chunkLines > 0 && chunkCnt >= chunkLines);
                        if (overTime || overLines) {
                            closeChunk();
                            openChunk(gts, 0);
                        }
                    }
                    double outTs = gts - chunkBase;
                    sw.WriteLine(outTs.ToString("0.000000", Inv) + line.Substring(e));
                    chunkCnt++;
                    chunkLast = gts;
                    totalLines++;
                }
            }
            if (i < n - 1) offset += (maxTs[i] - minTs[i]) + gapMs / 1000.0;
            else st.TotalSec = offset + (maxTs[i] - minTs[i]);
        }
        closeChunk();
        st.Parts = partNo;

        // 收尾：确定最终命名（单分片 -> outPath；多分片 -> _part001...）
        for (int pi = 1; pi <= partNo; pi++) {
            string tmp = tempBase + "_part" + pi.ToString("000") + Path.GetExtension(outPath);
            string fin = (partNo == 1) ? outPath : PartPath(outPath, pi);
            if (File.Exists(fin)) File.Delete(fin);
            File.Move(tmp, fin);
            st.PartFiles[pi - 1] = fin;
        }
        st.Lines = totalLines;
        return st;
    }
}

public class BlfMergeStat {
    public int Files;
    public long Objects;
    public double TotalSec;
    public double[] Durations;
    public double[] Offsets;
    public long[] FileObjects;
}

public static class BlfMerger {
    const int FileHeaderSize = 144;
    const int MaxContainer = 128 * 1024;

    static ushort U16(byte[] b, int o) { return (ushort)(b[o] | (b[o + 1] << 8)); }
    static uint U32(byte[] b, int o) { return (uint)(b[o] | (b[o + 1] << 8) | (b[o + 2] << 16) | (b[o + 3] << 24)); }
    static ulong U64(byte[] b, int o) { return (ulong)U32(b, o) | ((ulong)U32(b, o + 4) << 32); }
    static void P16(byte[] b, int o, int v) { b[o] = (byte)(v & 0xFF); b[o + 1] = (byte)((v >> 8) & 0xFF); }
    static void P32(byte[] b, int o, uint v) { b[o] = (byte)v; b[o + 1] = (byte)(v >> 8); b[o + 2] = (byte)(v >> 16); b[o + 3] = (byte)(v >> 24); }
    static void P64(byte[] b, int o, ulong v) { P32(b, o, (uint)v); P32(b, o + 4, (uint)(v >> 32)); }

    static byte[] ReadExactOrNull(Stream s, int n) {
        byte[] buf = new byte[n];
        int got = 0;
        while (got < n) {
            int r = s.Read(buf, got, n - got);
            if (r <= 0) break;
            got += r;
        }
        if (got == 0) return null;
        if (got < n) throw new Exception("文件不完整");
        return buf;
    }

    static uint Adler32(byte[] data, int offset, int count) {
        uint a = 1, b = 0;
        int i = offset, end = offset + count;
        while (i < end) {
            int chunk = Math.Min(end - i, 3800);
            for (int k = 0; k < chunk; k++) { a += data[i + k]; b += a; }
            a %= 65521; b %= 65521;
            i += chunk;
        }
        return (b << 16) | a;
    }

    static byte[] CompressZlib(byte[] data, int offset, int count) {
        using (MemoryStream outp = new MemoryStream()) {
            outp.WriteByte(0x78); outp.WriteByte(0x9C);
            using (DeflateStream ds = new DeflateStream(outp, CompressionLevel.Optimal, true)) {
                ds.Write(data, offset, count);
            }
            uint ad = Adler32(data, offset, count);
            outp.WriteByte((byte)(ad >> 24)); outp.WriteByte((byte)(ad >> 16));
            outp.WriteByte((byte)(ad >> 8)); outp.WriteByte((byte)ad);
            return outp.ToArray();
        }
    }

    static byte[] DecompressZlib(byte[] data, int offset, int count, int expected) {
        if (count < 6) throw new Exception("压缩数据长度无效");
        using (MemoryStream ms = new MemoryStream(data, offset + 2, count - 6, false))
        using (DeflateStream ds = new DeflateStream(ms, CompressionMode.Decompress))
        using (MemoryStream outp = new MemoryStream(expected > 0 ? expected : 4096)) {
            byte[] buf = new byte[65536];
            int r;
            while ((r = ds.Read(buf, 0, buf.Length)) > 0) outp.Write(buf, 0, r);
            return outp.ToArray();
        }
    }

    static byte[] ReadFileHeader(string path) {
        using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite)) {
            byte[] h = new byte[FileHeaderSize];
            int got = 0;
            while (got < h.Length) { int r = fs.Read(h, got, h.Length - got); if (r <= 0) break; got += r; }
            if (got < 72 || h[0] != (byte)'L' || h[1] != (byte)'O' || h[2] != (byte)'G' || h[3] != (byte)'G')
                throw new Exception("不是有效的 BLF 文件: " + Path.GetFileName(path));
            return h;
        }
    }

    // 依次解压所有日志容器，返回未压缩数据块
    static IEnumerable<byte[]> ReadContainers(string path) {
        using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite, 1 << 20)) {
            byte[] head = ReadExactOrNull(fs, 72);
            if (head == null || head[0] != (byte)'L' || head[1] != (byte)'O' || head[2] != (byte)'G' || head[3] != (byte)'G')
                throw new Exception("不是有效的 BLF 文件: " + Path.GetFileName(path));
            int headerSize = (int)U32(head, 4);
            if (headerSize < 72) headerSize = FileHeaderSize;
            if (headerSize > 72) {
                long skip = headerSize - 72;
                if (fs.Length - fs.Position < skip) throw new Exception("BLF 文件头不完整: " + Path.GetFileName(path));
                fs.Seek(skip, SeekOrigin.Current);
            }
            while (true) {
                byte[] bh = ReadExactOrNull(fs, 16);
                if (bh == null) yield break;
                if (bh[0] != (byte)'L' || bh[1] != (byte)'O' || bh[2] != (byte)'B' || bh[3] != (byte)'J')
                    throw new Exception("BLF 数据块签名错误: " + Path.GetFileName(path));
                uint objSize = U32(bh, 8);
                uint objType = U32(bh, 12);
                if (objSize < 16 || objSize > 0x7FFFFFFF) throw new Exception("BLF 数据块大小无效: " + Path.GetFileName(path));
                int restLen = (int)objSize - 16;
                byte[] rest = restLen > 0 ? ReadExactOrNull(fs, restLen) : new byte[0];
                if (rest == null) throw new Exception("BLF 数据块不完整: " + Path.GetFileName(path));
                int pad = (int)(objSize % 4);
                if (pad > 0) {
                    byte[] p = ReadExactOrNull(fs, pad);
                    if (p == null) throw new Exception("BLF 数据块不完整: " + Path.GetFileName(path));
                }
                if (objType != 10) continue; // 只处理日志容器，跳过 restore point 等
                if (restLen < 16) throw new Exception("BLF 日志容器头不完整: " + Path.GetFileName(path));
                int method = U16(rest, 0);
                int uncompSize = (int)U32(rest, 8);
                int payloadLen = restLen - 16;
                byte[] data;
                if (method == 0) {
                    data = new byte[payloadLen];
                    Buffer.BlockCopy(rest, 16, data, 0, payloadLen);
                } else if (method == 2) {
                    data = DecompressZlib(rest, 16, payloadLen, uncompSize);
                } else {
                    continue;
                }
                if (uncompSize > 0 && data.Length != uncompSize)
                    throw new Exception("BLF 容器解压大小不符: " + Path.GetFileName(path));
                yield return data;
            }
        }
    }

    // 解析容器流中的对象（对象可能跨容器）
    static IEnumerable<byte[]> EnumerateObjects(string path) {
        byte[] carry = new byte[0];
        foreach (byte[] chunk in ReadContainers(path)) {
            byte[] data;
            if (carry.Length == 0) {
                data = chunk;
            } else {
                data = new byte[carry.Length + chunk.Length];
                Buffer.BlockCopy(carry, 0, data, 0, carry.Length);
                Buffer.BlockCopy(chunk, 0, data, carry.Length, chunk.Length);
            }
            int pos = 0;
            int len = data.Length;
            while (pos < len) {
                int remain = len - pos;
                if (remain < 16) break;
                int win = Math.Min(8, remain - 3);
                int found = -1;
                for (int k = 0; k < win; k++) {
                    if (data[pos + k] == (byte)'L' && data[pos + k + 1] == (byte)'O' &&
                        data[pos + k + 2] == (byte)'B' && data[pos + k + 3] == (byte)'J') { found = k; break; }
                }
                if (found < 0) {
                    bool allZero = true;
                    for (int k = 0; k < Math.Min(remain, 8); k++) if (data[pos + k] != 0) { allZero = false; break; }
                    if (allZero) break;
                    throw new Exception("BLF 数据损坏（找不到对象头）: " + Path.GetFileName(path));
                }
                pos += found;
                remain = len - pos;
                if (remain < 16) break;
                int headerVersion = U16(data, pos + 6);
                uint objSize = U32(data, pos + 8);
                if (objSize < 32 || objSize > 0x7FFFFFFF) throw new Exception("BLF 对象大小无效: " + Path.GetFileName(path));
                if ((long)remain < (long)objSize) break; // 跨容器，等待后续数据
                if (headerVersion == 1 || headerVersion == 2) {
                    byte[] obj = new byte[(int)objSize];
                    Buffer.BlockCopy(data, pos, obj, 0, (int)objSize);
                    yield return obj;
                }
                pos += (int)objSize;
            }
            carry = new byte[len - pos];
            Buffer.BlockCopy(data, pos, carry, 0, carry.Length);
        }
        if (carry.Length >= 16) {
            bool allZero = true;
            for (int k = 0; k < carry.Length; k++) if (carry[k] != 0) { allZero = false; break; }
            if (!allZero) throw new Exception("BLF 文件不完整: " + Path.GetFileName(path));
        }
    }

    static long TsToNs(byte[] obj) {
        uint flags = U32(obj, 16);
        ulong ts = U64(obj, 24);
        if (flags == 1) return (long)ts * 10000L;
        return (long)ts;
    }

    static void ShiftObject(byte[] obj, long deltaNs) {
        int hv = U16(obj, 6);
        uint flags = U32(obj, 16);
        ulong ts = U64(obj, 24);
        if (flags == 1) {
            long deltaTicks = deltaNs >= 0 ? (deltaNs + 5000L) / 10000L : -((-deltaNs + 5000L) / 10000L);
            long nt = (long)ts + deltaTicks; if (nt < 0) nt = 0;
            P64(obj, 24, (ulong)nt);
            if (hv == 2 && obj.Length >= 40) {
                ulong ots = U64(obj, 32);
                if (ots != 0) { long no = (long)ots + deltaTicks; if (no < 0) no = 0; P64(obj, 32, (ulong)no); }
            }
        } else {
            long nt = (long)ts + deltaNs; if (nt < 0) nt = 0;
            P64(obj, 24, (ulong)nt);
            if (hv == 2 && obj.Length >= 40) {
                ulong ots = U64(obj, 32);
                if (ots != 0) { long no = (long)ots + deltaNs; if (no < 0) no = 0; P64(obj, 32, (ulong)no); }
            }
        }
    }

    static bool TryReadSystemTime(byte[] b, int o, out DateTime dt) {
        dt = DateTime.MinValue;
        int year = U16(b, o), month = U16(b, o + 2), day = U16(b, o + 6);
        int hour = U16(b, o + 8), minute = U16(b, o + 10), sec = U16(b, o + 12), ms = U16(b, o + 14);
        if (year < 1980 || month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59 || sec > 59 || ms > 999) return false;
        try { dt = new DateTime(year, month, day, hour, minute, sec, ms, DateTimeKind.Utc); return true; } catch { return false; }
    }

    static void WriteSystemTime(byte[] b, int o, DateTime dt) {
        P16(b, o, dt.Year); P16(b, o + 2, dt.Month); P16(b, o + 4, (int)dt.DayOfWeek); P16(b, o + 6, dt.Day);
        P16(b, o + 8, dt.Hour); P16(b, o + 10, dt.Minute); P16(b, o + 12, dt.Second); P16(b, o + 14, dt.Millisecond);
    }

    class BlfStreamWriter {
        readonly FileStream fs;
        readonly byte[] buf = new byte[MaxContainer];
        int bufLen = 0;
        public long UncompressedSize = 0;
        public long ObjectCount = 0;
        public BlfStreamWriter(FileStream fs) { this.fs = fs; }
        public void WriteObject(byte[] obj) {
            int off = 0;
            while (off < obj.Length) {
                int space = MaxContainer - bufLen;
                int take = Math.Min(space, obj.Length - off);
                Buffer.BlockCopy(obj, off, buf, bufLen, take);
                bufLen += take; off += take;
                if (bufLen >= MaxContainer) FlushContainer();
            }
            ObjectCount++;
        }
        public void Finish() { FlushContainer(); }
        void FlushContainer() {
            if (bufLen == 0) return;
            byte[] comp = CompressZlib(buf, 0, bufLen);
            uint objSize = (uint)(32 + comp.Length);
            byte[] h = new byte[32];
            h[0] = (byte)'L'; h[1] = (byte)'O'; h[2] = (byte)'B'; h[3] = (byte)'J';
            P16(h, 4, 16); P16(h, 6, 1); P32(h, 8, objSize); P32(h, 12, 10);
            P16(h, 16, 2); // zlib
            P32(h, 24, (uint)bufLen);
            fs.Write(h, 0, 32);
            fs.Write(comp, 0, comp.Length);
            int pad = (int)(objSize % 4);
            for (int i = 0; i < pad; i++) fs.WriteByte(0);
            UncompressedSize += 32 + bufLen;
            bufLen = 0;
        }
    }

    public static BlfMergeStat Merge(List<string> files, string outPath, double gapMs) {
        if (files == null || files.Count == 0) throw new Exception("没有可合并的 BLF 文件");
        int n = files.Count;
        BlfMergeStat st = new BlfMergeStat();
        st.Files = n;
        st.Durations = new double[n];
        st.Offsets = new double[n];
        st.FileObjects = new long[n];
        long[] minNs = new long[n], maxNs = new long[n];
        byte[] firstHeader = ReadFileHeader(files[0]);
        for (int i = 0; i < n; i++) {
            long mn = long.MaxValue, mx = long.MinValue, cnt = 0;
            foreach (byte[] obj in EnumerateObjects(files[i])) {
                long ns = TsToNs(obj);
                if (ns < mn) mn = ns;
                if (ns > mx) mx = ns;
                cnt++;
            }
            if (cnt == 0) throw new Exception("BLF 文件中没有可合并的数据对象: " + Path.GetFileName(files[i]));
            minNs[i] = mn; maxNs[i] = mx; st.FileObjects[i] = cnt;
        }

        long gapNs = (long)Math.Round(gapMs * 1000000.0);
        long totalNs = 0;
        long totalObjects = 0;
        string tmpPath = outPath + ".tmp";
        try {
            using (FileStream fs = new FileStream(tmpPath, FileMode.Create, FileAccess.ReadWrite, FileShare.None, 1 << 20)) {
                fs.Write(new byte[FileHeaderSize], 0, FileHeaderSize);
                BlfStreamWriter w = new BlfStreamWriter(fs);
                long offsetNs = 0;
                for (int i = 0; i < n; i++) {
                    long dur = maxNs[i] - minNs[i];
                    st.Durations[i] = dur / 1e9;
                    st.Offsets[i] = offsetNs / 1e9;
                    long delta = offsetNs - minNs[i];
                    foreach (byte[] obj in EnumerateObjects(files[i])) {
                        ShiftObject(obj, delta);
                        w.WriteObject(obj);
                    }
                    offsetNs += dur + gapNs;
                }
                totalNs = offsetNs - gapNs;
                if (totalNs < 0) totalNs = 0;
                w.Finish();
                totalObjects = w.ObjectCount;
                long fileSize = fs.Position;

                byte[] hdr = new byte[FileHeaderSize];
                hdr[0] = (byte)'L'; hdr[1] = (byte)'O'; hdr[2] = (byte)'G'; hdr[3] = (byte)'G';
                P32(hdr, 4, FileHeaderSize);
                bool anyApp = false;
                for (int i = 8; i < 16; i++) { hdr[i] = firstHeader[i]; if (firstHeader[i] != 0) anyApp = true; }
                if (!anyApp) { hdr[8] = 5; hdr[12] = 2; hdr[13] = 6; hdr[14] = 8; hdr[15] = 1; }
                P64(hdr, 16, (ulong)fileSize);
                P64(hdr, 24, (ulong)w.UncompressedSize);
                P32(hdr, 32, (uint)totalObjects);
                P32(hdr, 36, 0);
                DateTime start;
                if (TryReadSystemTime(firstHeader, 40, out start)) {
                    WriteSystemTime(hdr, 40, start);
                    long ticks = totalNs / 100L;
                    DateTime stop;
                    try { stop = start.AddTicks(ticks); } catch { stop = start; }
                    WriteSystemTime(hdr, 56, stop);
                }
                fs.Position = 0;
                fs.Write(hdr, 0, hdr.Length);
                fs.Flush();
            }
            if (File.Exists(outPath)) File.Delete(outPath);
            File.Move(tmpPath, outPath);
        } catch {
            try { if (File.Exists(tmpPath)) File.Delete(tmpPath); } catch { }
            throw;
        }
        st.Objects = totalObjects;
        st.TotalSec = totalNs / 1e9;
        return st;
    }
}
'@
try { Add-Type -TypeDefinition $coreSrc -Language CSharp -ErrorAction Stop }
catch { Write-Host ('C# 内核编译失败: ' + $_.Exception.Message) -ForegroundColor Red; exit 1 }

# ---- 原子输出：先写唯一临时文件（同目录、同扩展名），成功后再替换最终输出 ----
# 旧输出在合并成功前一律保留；合并失败时删除临时文件、旧结果不受影响。
$outDir  = [System.IO.Path]::GetDirectoryName($OutFile)
$outBase = [System.IO.Path]::GetFileNameWithoutExtension($OutFile)
$outExt  = [System.IO.Path]::GetExtension($OutFile)
if ([string]::IsNullOrEmpty($outExt)) { $outExt = $(if ($isBlf) { '.blf' } else { '.asc' }) }
$guid    = [Guid]::NewGuid().ToString('N')
$tmpBase = '__merge_tmp_' + $guid
$tmpOut  = Join-Path $outDir ($tmpBase + $outExt)
# 旧派生文件（merged / merged_gNN / *_partNNN）的命名规则
$cleanRe = '^' + [regex]::Escape($outBase) + '(_g[0-9]+)?(_part[0-9]+)?' + [regex]::Escape($outExt) + '$'

function Get-TempPartPath { param([int]$n) Join-Path $outDir ($tmpBase + '_part' + $n.ToString('000') + $outExt) }
function Get-FinalPartPath { param([int]$n) Join-Path $outDir ($outBase + '_part' + $n.ToString('000') + $outExt) }

# 清理本轮产生的临时文件（含 C# 内核的 __asc_tmp_ 中间分片及 BLF 的 .tmp）
function Remove-TempOutputs {
    $temps = @(Get-ChildItem -LiteralPath $outDir -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like ($tmpBase + '*') -or $_.Name -like ('__asc_tmp_' + $tmpBase + '*') })
    foreach ($tf in $temps) { try { Remove-Item -LiteralPath $tf.FullName -Force } catch { } }
    try { if (Test-Path -LiteralPath ($tmpOut + '.tmp')) { Remove-Item -LiteralPath ($tmpOut + '.tmp') -Force } } catch { }
}

# 成功后：把临时文件移动到最终路径，再清理旧的派生文件（保留本轮刚生成的文件）
function Publish-TempOutputs {
    param([string[]]$TempFiles, [string[]]$FinalFiles)
    for ($i = 0; $i -lt $TempFiles.Count; $i++) {
        $tf = $TempFiles[$i]; $ff = $FinalFiles[$i]
        if (-not (Test-Path -LiteralPath $tf)) { throw ('临时输出文件不存在: ' + $tf) }
        if (Test-Path -LiteralPath $ff) { try { Remove-Item -LiteralPath $ff -Force } catch { } }
        Move-Item -LiteralPath $tf -Destination $ff -Force
    }
    $oldFiles = @(Get-ChildItem -LiteralPath $outDir -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match $cleanRe -and $_.FullName -notin $FinalFiles })
    foreach ($of in $oldFiles) { try { Remove-Item -LiteralPath $of.FullName -Force } catch { } }
}

$logLines = New-Object System.Collections.ArrayList

# ============================ BLF 二进制合并 ============================
if ($isBlf) {
    $fileList = New-Object 'System.Collections.Generic.List[string]'
    foreach ($f in $files) { $fileList.Add($f.FullName) }
    [void]$logLines.Add('=== BLF merge ===')
    [void]$logLines.Add('Output: ' + $OutFile)
    [void]$logLines.Add('Files : ' + $files.Count)
    [void]$logLines.Add('GapMs : ' + $GapMs)
    [void]$logLines.Add('')

    Write-Host ''
    Write-Host ('----- 合并 ' + $files.Count + ' 个 BLF 文件 -> ' + [System.IO.Path]::GetFileName($OutFile) + ' -----') -ForegroundColor Cyan
    try {
        $stat = [BlfMerger]::Merge($fileList, $tmpOut, $GapMs)
        # 成功：用临时文件替换最终输出，再清理旧的派生文件
        Publish-TempOutputs @($tmpOut) @($OutFile)
    } catch {
        Write-Host ('合并失败: ' + $_.Exception.Message) -ForegroundColor Red
        [void]$logLines.Add('FAILED: ' + $_.Exception.Message)
        Remove-TempOutputs
        try { [System.IO.File]::WriteAllLines((Join-Path $Dir 'merge_asc.log'), [string[]]$logLines.ToArray(), $utf8NoBom) } catch { }
        exit 1
    }
    for ($i = 0; $i -lt $files.Count; $i++) {
        $line = ('{0,2}. {1}   时长={2:0.000}s  偏移={3:0.000}s  对象={4}' -f ($i + 1), $files[$i].Name, $stat.Durations[$i], $stat.Offsets[$i], $stat.FileObjects[$i])
        Write-Host $line
        [void]$logLines.Add($line)
    }
    $summary = ('合并完成: ' + $stat.Files + ' 个文件, 对象 ' + $stat.Objects + ' 个, 总时长 ' + ([math]::Round($stat.TotalSec, 3)) + 's, 输出 1 个文件 -> ' + [System.IO.Path]::GetFileName($OutFile))
    Write-Host $summary -ForegroundColor Green
    [void]$logLines.Add($summary)
    try { [System.IO.File]::WriteAllLines((Join-Path $Dir 'merge_asc.log'), [string[]]$logLines.ToArray(), $utf8NoBom) } catch { }
    exit 0
}

# ============================ 文本日志合并 ============================
$fileList = New-Object 'System.Collections.Generic.List[string]'
$encArr = New-Object 'System.Text.Encoding[]' $files.Count
$encNames = @()
for ($i = 0; $i -lt $files.Count; $i++) {
    $fileList.Add($files[$i].FullName)
    $ei = Get-EncInfo $files[$i].FullName
    $encArr[$i] = $ei.EncObj
    $encNames += $ei.Enc
}

[void]$logLines.Add('=== ASC merge ===')
[void]$logLines.Add('Output: ' + $OutFile)
[void]$logLines.Add('Files : ' + $files.Count)
[void]$logLines.Add('GapMs : ' + $GapMs + '  ChunkSec: ' + $ChunkSec + '  ChunkLines: ' + $ChunkLines)
[void]$logLines.Add('')

Write-Host ''
Write-Host ('----- 合并 ' + $files.Count + ' 个文件 -> ' + [System.IO.Path]::GetFileName($OutFile) + ' -----') -ForegroundColor Cyan
try {
    $stat = [AscMerger]::Run($fileList, $encArr, $tmpOut, $GapMs, $encArr[0], $ChunkSec, $ChunkLines, (-not $NoSeamMark))
    $tempFiles = @(); $finalFiles = @()
    if ($stat.Parts -gt 1) {
        for ($pi = 1; $pi -le $stat.Parts; $pi++) {
            $tempFiles += (Get-TempPartPath $pi)
            $finalFiles += (Get-FinalPartPath $pi)
        }
    } else {
        $tempFiles = @($tmpOut)
        $finalFiles = @($OutFile)
    }
    # 成功：用临时文件替换最终输出，再清理旧的派生文件
    Publish-TempOutputs $tempFiles $finalFiles
    # 让日志中显示最终文件名（而非临时名），保持日志行为不变
    for ($pi = 0; $pi -lt $finalFiles.Count; $pi++) { $stat.PartFiles[$pi] = $finalFiles[$pi] }
} catch {
    Write-Host ('合并失败: ' + $_.Exception.Message) -ForegroundColor Red
    [void]$logLines.Add('FAILED: ' + $_.Exception.Message)
    Remove-TempOutputs
    try { [System.IO.File]::WriteAllLines((Join-Path $Dir 'merge_asc.log'), [string[]]$logLines.ToArray(), $utf8NoBom) } catch { }
    exit 1
}

for ($i = 0; $i -lt $files.Count; $i++) {
    $line = ('{0,2}. {1}   原始时间戳={2:0.000000}~{3:0.000000}  时长={4:0.000}s  偏移={5:0.000}s  编码={6}' -f ($i + 1), $files[$i].Name, $stat.RawMin[$i], $stat.RawMax[$i], $stat.Durations[$i], $stat.Offsets[$i], $encNames[$i])
    Write-Host $line
    [void]$logLines.Add($line)
    if ([math]::Abs($stat.RawMin[$i]) -gt 0.000001) {
        $warn = '      ^ 时间戳非 0 起点，已归一化'
        Write-Host $warn -ForegroundColor Yellow
        [void]$logLines.Add($warn)
    }
}
if ($stat.Parts -gt 1) {
    Write-Host ('    分片: ' + $stat.Parts + ' 个')
    for ($pp = 0; $pp -lt $stat.Parts; $pp++) {
        $pl = ('       ' + [System.IO.Path]::GetFileName($stat.PartFiles[$pp]) + '  时长=' + ([math]::Round($stat.PartDur[$pp], 3)) + 's  数据行=' + $stat.PartLines[$pp])
        Write-Host $pl
        [void]$logLines.Add($pl)
    }
}

$summary = ('合并完成: ' + $stat.Files + ' 个文件, 数据行 ' + $stat.Lines + ', 总时长 ' + ([math]::Round($stat.TotalSec, 3)) + 's, 输出 ' + $stat.Parts + ' 个文件 -> ' + [System.IO.Path]::GetFileName($stat.PartFiles[0]))
Write-Host $summary -ForegroundColor Green
[void]$logLines.Add($summary)
try { [System.IO.File]::WriteAllLines((Join-Path $Dir 'merge_asc.log'), [string[]]$logLines.ToArray(), $utf8NoBom) } catch { }
exit 0
