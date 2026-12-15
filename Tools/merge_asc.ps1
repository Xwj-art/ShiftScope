# ============================================================================
#  一键合并 / 拆分 ASC（每 N 个文件一组，默认 5）
#    · 按文件名排序后，每 BatchSize 个文件合并成一个独立 ASC（时间戳从 0 起）
#    · 输出 merged_g01.asc / merged_g02.asc ...；只有一组时输出 merged.asc
#    · 可选：-ChunkSec / -ChunkLines 把每组结果再切成更小的 ASC
#  用法：合并ASC.bat / 合并拆分ASC.bat
#        merge_asc.ps1 -Dir "D:\logs" [-BatchSize 5] [-OutFile "..."] [-ChunkSec 30] [-ChunkLines 500000] [-GapMs 0]
# ============================================================================
param(
    [string]$Dir = '',
    [string]$OutFile = '',
    [int]$BatchSize = 5,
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
if ([string]::IsNullOrWhiteSpace($OutFile)) { $OutFile = Join-Path $Dir 'merged.asc' }

$splitMode = ($ChunkSec -gt 0 -or $ChunkLines -gt 0)
$files = @(Get-ChildItem -LiteralPath $Dir -File -Filter '*.asc' -ErrorAction SilentlyContinue |
    Where-Object {
        $_.FullName -ne $OutFile -and
        $_.Name -notmatch '^merged.*\.asc$'
    } | Sort-Object Name)
if ($files.Count -eq 0) {
    Write-Host '没有找到 .asc 文件（已排除 merged*.asc）。' -ForegroundColor Yellow
    exit 0
}

Write-Host '============================================================'
Write-Host (' 目标目录: ' + $Dir)
Write-Host (' 输出前缀: ' + [System.IO.Path]::GetFileNameWithoutExtension($OutFile) + '_gNN.asc')
Write-Host (' 待合并  : ' + $files.Count + ' 个 .asc')
Write-Host (' 分组大小: 每 ' + $BatchSize + ' 个文件合并为一个输出')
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
        if (partNo <= 1 && outPath.EndsWith("merged.asc", StringComparison.OrdinalIgnoreCase)) { }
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
'@
try { Add-Type -TypeDefinition $coreSrc -Language CSharp -ErrorAction Stop }
catch { Write-Host ('C# 内核编译失败: ' + $_.Exception.Message) -ForegroundColor Red; exit 1 }


# 计算分组：每组 BatchSize 个
$groups = @()
for ($gi = 0; $gi -lt $files.Count; $gi += $BatchSize) {
    $end = [math]::Min($gi + $BatchSize, $files.Count) - 1
    $groups += ,@($files[$gi..$end])
}
$groupCount = $groups.Count

# 输出组文件名：只有一组 -> merged.asc；多组 -> merged_g01.asc ...
$baseName = [System.IO.Path]::GetFileNameWithoutExtension($OutFile)
$extName  = [System.IO.Path]::GetExtension($OutFile)
if ([string]::IsNullOrEmpty($extName)) { $extName = '.asc' }
$outDir = [System.IO.Path]::GetDirectoryName($OutFile)

function Get-GroupOutPath {
    param([int]$Index, [int]$Total)
    if ($Total -le 1) { return $OutFile }
    return [System.IO.Path]::Combine($outDir, $baseName + '_g' + $Index.ToString('00') + $extName)
}

# 清理上一次生成的输出文件（组文件 + 其分片）
$cleanRe = '^' + [regex]::Escape($baseName) + '(_g[0-9]+)?(_part[0-9]+)?' + [regex]::Escape($extName) + '$'
$oldFiles = @(Get-ChildItem -LiteralPath $Dir -File -Filter '*.asc' -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match $cleanRe })
foreach ($of in $oldFiles) { try { Remove-Item -LiteralPath $of.FullName -Force } catch { } }

$logLines = New-Object System.Collections.ArrayList
[void]$logLines.Add('=== ASC merge (batch) ===')
[void]$logLines.Add('BatchSize: ' + $BatchSize + '  Groups: ' + $groupCount)
[void]$logLines.Add('GapMs : ' + $GapMs + '  ChunkSec: ' + $ChunkSec + '  ChunkLines: ' + $ChunkLines)

$grandLines = 0
$grandParts = 0
$grandSec = 0.0

for ($g = 0; $g -lt $groupCount; $g++) {
    $grp = $groups[$g]
    $gOut = Get-GroupOutPath ($g + 1) $groupCount
    $gBase = [System.IO.Path]::GetFileNameWithoutExtension($gOut)
    $gExt  = [System.IO.Path]::GetExtension($gOut)

    # 清理该组可能残留的分片
    $gOld = @(Get-ChildItem -LiteralPath $Dir -File -Filter ($gBase + '_part*' + $gExt) -ErrorAction SilentlyContinue)
    foreach ($of in $gOld) { try { Remove-Item -LiteralPath $of.FullName -Force } catch { } }

    $fileList = New-Object 'System.Collections.Generic.List[string]'
    $encArr = New-Object 'System.Text.Encoding[]' $grp.Count
    $encNames = @()
    for ($i = 0; $i -lt $grp.Count; $i++) {
        [void]$fileList.Add($grp[$i].FullName)
        $ei = Get-EncInfo $grp[$i].FullName
        $encArr[$i] = $ei.EncObj
        $encNames += $ei.Enc
    }

    Write-Host ''
    Write-Host ('----- 组 ' + ($g + 1) + '/' + $groupCount + ': ' + $grp.Count + ' 个文件 -> ' + [System.IO.Path]::GetFileName($gOut) + ' -----') -ForegroundColor Cyan
    [void]$logLines.Add('')
    [void]$logLines.Add('--- Group ' + ($g + 1) + '/' + $groupCount + ' -> ' + [System.IO.Path]::GetFileName($gOut) + ' ---')

    try {
        $stat = [AscMerger]::Run($fileList, $encArr, $gOut, $GapMs, $encArr[0], $ChunkSec, $ChunkLines, (-not $NoSeamMark))
    } catch {
        Write-Host ('组 ' + ($g + 1) + ' 合并失败: ' + $_.Exception.Message) -ForegroundColor Red
        continue
    }

    for ($i = 0; $i -lt $grp.Count; $i++) {
        $line = ('{0,2}. {1}   原始时间戳={2:0.000000}~{3:0.000000}  时长={4:0.000}s  偏移={5:0.000}s  编码={6}' -f ($i + 1), $grp[$i].Name, $stat.RawMin[$i], $stat.RawMax[$i], $stat.Durations[$i], $stat.Offsets[$i], $encNames[$i])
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
    $gSum = ('    组完成: ' + $stat.Files + ' 个文件, 数据行 ' + $stat.Lines + ', 时长 ' + ([math]::Round($stat.TotalSec, 3)) + 's, 输出 ' + $stat.Parts + ' 个文件')
    Write-Host $gSum -ForegroundColor Green
    [void]$logLines.Add($gSum)

    $grandLines += $stat.Lines
    $grandParts += $stat.Parts
    $grandSec   += $stat.TotalSec
}

Write-Host ''
$summary = ('全部完成: ' + $groupCount + ' 组, 共 ' + $files.Count + ' 个源文件, 数据行 ' + $grandLines + ', 总时长 ' + ([math]::Round($grandSec, 3)) + 's, 输出 ' + $grandParts + ' 个 ASC 文件')
Write-Host $summary -ForegroundColor Green
[void]$logLines.Add($summary)
try { [System.IO.File]::WriteAllLines((Join-Path $Dir 'merge_asc.log'), [string[]]$logLines.ToArray(), $utf8NoBom) } catch { }
exit 0
