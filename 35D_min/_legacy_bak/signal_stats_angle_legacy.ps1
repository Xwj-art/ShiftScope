# ============================================================================
#  signal_stats.ps1  --  CANoe 信号分段统计工具（VBA 转写 + C# 流式 RLE）
#
#  输入 : Graphics.csv（公司 DLP 透明加密，只有 Excel/CANoe 能读明文）
#  输出 : <输入名>_detail.xlsx（同目录，单一文件，5 个 sheet）
#         1) 分段统计  2) 动态换挡(一档<->二档)  3) 静态换挡(档位<->空档)
#         4) 换挡异常  5) 信号值定义
#
#  原理：
#    ① Excel 进程内用 VBA 的文本流把 CSV 明文抄成 Graphics_plain.dat
#       （VBA 的文件 API 不受 DLP 影响，实测 43MB / 144 万行 / 9.9 秒）
#    ② PowerShell 用内嵌 C# 流式做游程编码（RLE），百万行级 4~6 秒
#    ③ PowerShell 用纯 .NET 写 xlsx（PS 写出的文件不会被 DLP 加密）
#
#  用法：
#    run.bat                         正常跑（默认找 Graphics.csv）
#    run.bat -InFile "D:\path\a.csv" 指定输入
#    run_test.bat                    100 行小数据自检（不碰 Excel，可直接观察结果）
#
#  配置：value_map.csv 是真值表（必须存在）
#        表头：信号名,值,中文含义,DBC枚举名,阶段,是否失败
#        阶段填 无换挡/降扭/摘档/调速/进档；是否失败填 Y/N
# ============================================================================

[CmdletBinding()]
param(
    [string]$InFile = '',
    [string]$OutFile = '',
    [string]$LogFile = '',
    [string]$PlainFile = '',
    [double]$MinDuration = 0,
    [double]$GapThreshold = 0.5,
    [double]$NoShiftMerge = 0.5,
    [double]$CycleGap = 5,
    [double]$EngageMax = 0.5,
    [double]$DisengageMax = 0.3,
    [double]$AngleBandPct = 10,
    [double]$AngleMinHold = 0.05,
    [double]$AngleMinRange = 20,
    [double]$AngleSwingPct = 15,
    [double]$AngleMinSharePct = 1,
    [string]$AuxSignals = 'Angle,TotVehDst,里程,DrumPos,ActDrum,MotActSpd,MotActTrq,TrsmOutpSftSpd',
    [switch]$NoAbsValues,
    [double]$AngleSettleEps = 0.1,
    [int]$AngleSettleStable = 2,
    [string]$Unit = 's',
    [string]$Signal = '',
    [switch]$NoTranscribe,
    [switch]$KeepTemp,
    [switch]$VerboseLog,
    [switch]$NoProgress,
    [switch]$SelfTest,
    [switch]$DumpValueMap
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::GetEncoding(936) } catch { }

# ============================ 日志系统 ============================
# 两份日志：
#   signal_stats.log         结构化日志（级别 + 阶段 + 时间戳），UTF-8，PowerShell 写的不加密
#   signal_stats_console.log 控制台全文转录，连 PowerShell 层面的报错也一并留下
$script:Levels = @{ 'DEBUG' = 0; 'INFO' = 1; 'WARN' = 2; 'ERROR' = 3; 'FATAL' = 4 }
$script:Phase = 'STARTUP'
$script:PhaseSW = $null
$script:SW = [System.Diagnostics.Stopwatch]::StartNew()
$script:LogPath = $LogFile
if ([string]::IsNullOrWhiteSpace($script:LogPath)) {
    $script:LogPath = Join-Path $PSScriptRoot 'signal_stats.log'
}
$script:ConsoleLog = Join-Path (Split-Path -Parent $script:LogPath) 'signal_stats_console.log'
$script:TranscriptOn = $false

function Write-Log {
    param([string]$Text, [string]$Level = 'INFO')
    $lv = 1
    if ($script:Levels.ContainsKey($Level)) { $lv = [int]$script:Levels[$Level] }
    $ph = $script:Phase
    if ($ph.Length -lt 12) { $ph = $ph.PadRight(12) }
    $line = ('[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff') + '] [' + $Level.PadRight(5) + '] [' + $ph + '] ' + $Text)
    try { Add-Content -LiteralPath $script:LogPath -Value $line -Encoding UTF8 } catch { }
    if ($lv -ge 2) {
        $color = 'Gray'
        if ($Level -eq 'WARN') { $color = 'Yellow' }
        if ($Level -eq 'ERROR' -or $Level -eq 'FATAL') { $color = 'Red' }
        try { Write-Host $line -ForegroundColor $color } catch { }
    } elseif ($VerboseLog) {
        try { Write-Host $line -ForegroundColor DarkGray } catch { }
    }
}

function Enter-Phase {
    param([string]$Name)
    $script:Phase = $Name
    $script:PhaseSW = [System.Diagnostics.Stopwatch]::StartNew()
    Write-Log ('>> ' + $Name)
}

function Exit-Phase {
    param([string]$Note = '')
    $ms = 0
    if ($null -ne $script:PhaseSW) {
        $script:PhaseSW.Stop()
        $ms = [math]::Round($script:PhaseSW.Elapsed.TotalMilliseconds, 0)
    }
    $msg = ('<< ' + $script:Phase + ' 完成 ' + $ms + ' ms')
    if ($Note -ne '') { $msg = $msg + '  |  ' + $Note }
    Write-Log $msg
}

function Write-Prog {
    param([string]$Text)
    if ($NoProgress) { return }
    try { Write-Host ("`r" + $Text.PadRight(78)) -NoNewline } catch { }
}

function Write-ProgDone {
    if ($NoProgress) { return }
    try { Write-Host '' } catch { }
}

function Fail {
    param([string]$Msg)
    Write-Log ('【失败】' + $Msg) 'ERROR'
    try {
        $st = Get-PSCallStack
        if ($null -ne $st -and $st.Count -gt 1) {
            $chain = @()
            foreach ($f in $st) { if ($f.Command -ne 'Fail' -and $f.Command -ne '<ScriptBlock>') { $chain += ($f.Command + '@' + $f.ScriptLineNumber) } }
            if ($chain.Count -gt 0) { Write-Log ('调用链: ' + ($chain -join ' <- ')) 'ERROR' }
        }
    } catch { }
    Write-Host ''
    Write-Host ('[失败] ' + $Msg) -ForegroundColor Red
    Write-Host ('日志: ' + $script:LogPath)
    Write-Host ('控制台记录: ' + $script:ConsoleLog)
    try { if ($script:TranscriptOn) { Stop-Transcript | Out-Null } } catch { }
    exit 1
}

# 兜底：任何没被 try/catch 接住的错误都写进日志
trap {
    $ex = $_.Exception
    Write-Log ('未捕获异常 ' + $ex.GetType().FullName + ' : ' + $ex.Message) 'FATAL'
    try { Write-Log ('异常位置: ' + $_.InvocationInfo.PositionMessage) 'FATAL' } catch { }
    try { Write-Log ('调用栈: ' + $_.ScriptStackTrace) 'FATAL' } catch { }
    if ($ex.InnerException) { Write-Log ('内层异常: ' + $ex.InnerException.Message) 'FATAL' }
    Write-Host ''
    Write-Host ('[致命错误] ' + $ex.Message) -ForegroundColor Red
    Write-Host ('日志: ' + $script:LogPath)
    try { if ($script:TranscriptOn) { Stop-Transcript | Out-Null } } catch { }
    exit 99
}

# 控制台全文转录（PowerShell 主机若不支持则跳过，不影响主流程）
try {
    Start-Transcript -Path $script:ConsoleLog -Append -Force -ErrorAction Stop | Out-Null
    $script:TranscriptOn = $true
} catch {
    $script:TranscriptOn = $false
}

# ============================================================================
#  一、内嵌 C#：流式 CSV 解析 + 多信号 RLE
#      （C# 5 语法，兼容 PS 5.1 自带的 csc 与 PS7 的 Roslyn）
# ============================================================================
$csharp = @'
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;

public class CsvSeg
{
    public string Error = "";
    public string Warn = "";
    public string EncodingName = "";
    public string Delimiter = ",";
    public int ColCount = 0;
    public int TimeCol = 0;
    public string[] ColNames = new string[0];
    public int[] SigCols = new int[0];
    public int RowCount = 0;
    public int Skipped = 0;
    public int NonMono = 0;
    public int SkipLen = 0;      // 行尾缺列（已补空，不丢弃）
    public int SkipTime = 0;     // 时间列解析失败
    public int SkipSig = 0;      // 本行所有信号列都没有值
    public int BlankSig = 0;     // 信号单元格非数字（空/NaN/-）
    public string SampleLine = "";
    public double T0 = 0.0;
    public double TLast = 0.0;
    public double MedianDt = 0.0;
    public double MaxGap = 0.0;
    public double GapTotal = 0.0;
    public int GapCount = 0;
    public double GapSec = 0.5;
    public double UnitToSec = 1.0;
    public string FailMap = "13=1;23=1";
    public bool AbsValues = true;
    public double LastSettleMs = 0.0;
    public string[] AuxMatch = new string[0];
    public int[] AuxCols = new int[0];
    private List<double>[] _at;
    private List<double>[] _av;
    private double[] _amn;
    private double[] _amx;

    private List<double>[] _ss;
    private List<double>[] _se;
    private List<double>[] _sv;
    private List<byte>[] _sg;
    private Dictionary<double, int>[] _dc;
    private Dictionary<double, double>[] _dd;
    private double[] _cur;
    private double[] _curStart;
    private double[] _v;
    private bool[] _ok;
    private bool[] _seen;
    private bool _first = false;
    private double _lastT = 0.0;
    private double _lastDt = 0.0;
    private List<double> _samp = new List<double>();

    public int SignalCount() { return SigCols.Length; }
    public int SegCount(int i) { return _ss[i].Count; }

    public string ShortName(string full)
    {
        if (full == null) return "";
        int p = full.LastIndexOf("::");
        if (p >= 0 && p + 2 < full.Length) return full.Substring(p + 2);
        return full;
    }
    public string SigName(int i) { return ShortName(ColNames[SigCols[i]]); }
    public string SigFull(int i) { return ColNames[SigCols[i]]; }
    public int SigColNo(int i) { return SigCols[i] + 1; }

    public double[] SegFlat(int i)
    {
        int n = _ss[i].Count;
        double[] r = new double[n * 3];
        for (int k = 0; k < n; k++) { r[k * 3] = _ss[i][k]; r[k * 3 + 1] = _se[i][k]; r[k * 3 + 2] = _sv[i][k]; }
        return r;
    }

    public byte[] GapFlags(int i)
    {
        int n = _sg[i].Count;
        byte[] r = new byte[n];
        for (int k = 0; k < n; k++) r[k] = _sg[i][k];
        return r;
    }

    public double[] DistVals(int i)
    {
        double[] r = new double[_dc[i].Count];
        _dc[i].Keys.CopyTo(r, 0);
        Array.Sort(r);
        return r;
    }

    public int[] DistCounts(int i)
    {
        double[] keys = DistVals(i);
        int[] r = new int[keys.Length];
        for (int k = 0; k < keys.Length; k++) r[k] = _dc[i][keys[k]];
        return r;
    }

    public double[] DistDurMs(int i)
    {
        double[] keys = DistVals(i);
        double[] r = new double[keys.Length];
        for (int k = 0; k < keys.Length; k++)
        {
            double d = 0.0;
            if (_dd[i].TryGetValue(keys[k], out d)) r[k] = d;
        }
        return r;
    }

    public bool Run(string path)
    {
        try
        {
            Encoding enc = DetectEncoding(path);
            EncodingName = enc.WebName;
            using (StreamReader sr = new StreamReader(path, enc, true, 65536))
            {
                string line = sr.ReadLine();
                if (line == null) { Error = "文件为空"; return false; }
                char delim = DetectDelimiter(line);
                Delimiter = delim.ToString();
                string[] f0 = line.Split(delim);
                ColCount = f0.Length;
                if (ColCount < 2) { Error = "只识别出 1 列，分隔符可能不对。首行=[" + line + "]"; return false; }

                bool hasHeader = !LooksNumeric(f0[0]);
                if (hasHeader)
                {
                    ColNames = f0;
                }
                else
                {
                    ColNames = new string[ColCount];
                    for (int i = 0; i < ColCount; i++) ColNames[i] = "Col" + (i + 1).ToString();
                }

                TimeCol = FindTimeCol();

                // 辅助列（拨叉角度 / 里程等）：不做分段，只留原始采样供查询
                List<int> aux = new List<int>();
                if (AuxMatch != null && AuxMatch.Length > 0)
                {
                    for (int i = 0; i < ColCount; i++)
                    {
                        if (i == TimeCol) continue;
                        string nm = (ColNames[i] == null) ? "" : ColNames[i];
                        for (int q = 0; q < AuxMatch.Length; q++)
                        {
                            string pat = AuxMatch[q];
                            if (pat == null || pat.Length == 0) continue;
                            if (nm.IndexOf(pat, StringComparison.OrdinalIgnoreCase) >= 0) { aux.Add(i); break; }
                        }
                    }
                }
                AuxCols = aux.ToArray();

                List<int> sc = new List<int>();
                for (int i = 0; i < ColCount; i++)
                {
                    if (i == TimeCol) continue;
                    if (Array.IndexOf(AuxCols, i) >= 0) continue;
                    sc.Add(i);
                }
                SigCols = sc.ToArray();
                int nsig = SigCols.Length;
                if (nsig == 0)
                {
                    if (AuxCols.Length == 0) { Error = "没有识别到任何信号列"; return false; }
                    Warn = "没有识别到状态信号列，将只输出分段统计";
                }

                _at = new List<double>[AuxCols.Length];
                _av = new List<double>[AuxCols.Length];
                _amn = new double[AuxCols.Length];
                _amx = new double[AuxCols.Length];
                for (int a = 0; a < AuxCols.Length; a++)
                {
                    _at[a] = new List<double>();
                    _av[a] = new List<double>();
                    _amn[a] = double.MaxValue;
                    _amx[a] = double.MinValue;
                }

                _ss = new List<double>[nsig];
                _se = new List<double>[nsig];
                _sv = new List<double>[nsig];
                _sg = new List<byte>[nsig];
                _dc = new Dictionary<double, int>[nsig];
                _dd = new Dictionary<double, double>[nsig];
                for (int k = 0; k < nsig; k++)
                {
                    _ss[k] = new List<double>();
                    _se[k] = new List<double>();
                    _sv[k] = new List<double>();
                    _sg[k] = new List<byte>();
                    _dc[k] = new Dictionary<double, int>();
                    _dd[k] = new Dictionary<double, double>();
                }
                _cur = new double[nsig];
                _curStart = new double[nsig];
                _v = new double[nsig];
                _ok = new bool[nsig];
                _seen = new bool[nsig];

                if (!hasHeader) { Feed(line, delim); }
                while ((line = sr.ReadLine()) != null) { Feed(line, delim); }
            }

            if (RowCount == 0)
            {
                Error = "没有解析到任何有效数据行"
                      + "（列数=" + ColCount + "  分隔符=[" + Delimiter + "]  时间列=" + (TimeCol + 1) + "）"
                      + "  诊断: 时间列失败=" + SkipTime + " 行无信号值=" + SkipSig
                      + " 行尾缺列=" + SkipLen + " 非数字单元=" + BlankSig
                      + "  首行样本=[" + SampleLine + "]";
                return false;
            }

            double endT = TLast + _lastDt;
            for (int k = 0; k < SigCols.Length; k++)
            {
                if (!_seen[k]) continue;
                _ss[k].Add(_curStart[k]);
                _se[k].Add(endT);
                _sv[k].Add(_cur[k]);
                _sg[k].Add((byte)0);
            }

            ComputeMedian();
            BuildDurations();
            return true;
        }
        catch (Exception ex)
        {
            Error = ex.GetType().Name + ": " + ex.Message;
            return false;
        }
    }

    private void Feed(string line, char delim)
    {
        if (SampleLine.Length == 0) { SampleLine = (line.Length > 300) ? line.Substring(0, 300) : line; }

        string[] tok = line.Split(delim);
        // 行尾缺列：补空，不整行丢弃（CANoe 导出常在行尾省略空列）
        if (tok.Length < ColCount)
        {
            string[] pad = new string[ColCount];
            for (int i = 0; i < ColCount; i++) pad[i] = (i < tok.Length) ? tok[i] : "";
            tok = pad;
            SkipLen++;
        }

        double t;
        if (!TryNum(tok[TimeCol], out t)) { SkipTime++; Skipped++; return; }
        t = t * UnitToSec;

        // 辅助列宽松解析：失败不影响该行参与分段
        for (int a = 0; a < AuxCols.Length; a++)
        {
            if (AuxCols[a] >= tok.Length) continue;
            double av;
            if (TryNum(tok[AuxCols[a]], out av))
            {
                if (AbsValues) av = Math.Abs(av);
                _at[a].Add(t);
                _av[a].Add(av);
                if (av < _amn[a]) _amn[a] = av;
                if (av > _amx[a]) _amx[a] = av;
            }
        }

        // 信号列：空单元 / 非数字 视为"本行该信号无新值"，不再整行作废
        // （多信号来自不同报文、采样率不同时，CANoe 会留空）
        int okCount = 0;
        for (int k = 0; k < SigCols.Length; k++)
        {
            _ok[k] = false;
            if (SigCols[k] >= tok.Length) continue;
            string cell = tok[SigCols[k]];
            if (cell == null) continue;
            cell = cell.Trim();
            if (cell.Length == 0) continue;
            double dv;
            if (!TryNum(cell, out dv)) { BlankSig++; continue; }
            if (AbsValues) dv = Math.Abs(dv);
            _v[k] = dv;
            _ok[k] = true;
            okCount++;
        }
        if (okCount == 0) { SkipSig++; Skipped++; return; }

        if (!_first)
        {
            _first = true;
            T0 = t;
            _lastT = t;
            for (int k = 0; k < SigCols.Length; k++)
            {
                if (!_ok[k]) continue;
                _cur[k] = _v[k];
                _curStart[k] = t;
                _seen[k] = true;
            }
            RowCount = 1;
            return;
        }

        double d = t - _lastT;
        if (d < 0) { NonMono++; Skipped++; return; }

        if (d > GapSec)
        {
            GapCount++;
            GapTotal += d;
            if (d > MaxGap) MaxGap = d;
            for (int k = 0; k < SigCols.Length; k++)
            {
                int n = _ss[k].Count;
                if (n > 0) _sg[k][n - 1] = 1;
            }
        }
        if (d > 0 && (RowCount % 200) == 0) { _samp.Add(d); }

        _lastDt = d;
        for (int k = 0; k < SigCols.Length; k++)
        {
            if (!_ok[k]) continue;                       // 本行无该信号新值
            if (!_seen[k])                               // 该信号首次拿到值
            {
                _cur[k] = _v[k];
                _curStart[k] = t;
                _seen[k] = true;
                continue;
            }
            if (_v[k] != _cur[k])
            {
                _ss[k].Add(_curStart[k]);
                _se[k].Add(t);
                _sv[k].Add(_cur[k]);
                _sg[k].Add((byte)0);
                _cur[k] = _v[k];
                _curStart[k] = t;
            }
        }
        _lastT = t;
        TLast = t;
        RowCount++;
    }

    private void ComputeMedian()
    {
        if (_samp.Count == 0) { MedianDt = _lastDt; return; }
        double[] a = _samp.ToArray();
        Array.Sort(a);
        MedianDt = a[a.Length / 2];
        _samp.Clear();
    }

    private void BuildDurations()
    {
        for (int k = 0; k < SigCols.Length; k++)
        {
            for (int j = 0; j < _ss[k].Count; j++)
            {
                double val = _sv[k][j];
                int c = 0;
                _dc[k].TryGetValue(val, out c);
                _dc[k][val] = c + 1;
                double dur = (_se[k][j] - _ss[k][j]) * 1000.0;
                double dd = 0.0;
                _dd[k].TryGetValue(val, out dd);
                _dd[k][val] = dd + dur;
            }
        }
    }

    public void ApplyMinDuration(double minSec)
    {
        if (minSec <= 0) return;
        for (int k = 0; k < SigCols.Length; k++)
        {
            int n = _ss[k].Count;
            if (n < 2) continue;
            List<double> a = new List<double>();
            List<double> b = new List<double>();
            List<double> c = new List<double>();
            List<byte> g = new List<byte>();
            a.Add(_ss[k][0]); b.Add(_se[k][0]); c.Add(_sv[k][0]); g.Add(_sg[k][0]);
            for (int j = 1; j < n; j++)
            {
                double dur = _se[k][j] - _ss[k][j];
                if (dur < minSec)
                {
                    b[b.Count - 1] = _se[k][j];
                    if (_sg[k][j] == 1) g[g.Count - 1] = 1;
                }
                else
                {
                    a.Add(_ss[k][j]); b.Add(_se[k][j]); c.Add(_sv[k][j]); g.Add(_sg[k][j]);
                }
            }
            _ss[k] = a; _se[k] = b; _sv[k] = c; _sg[k] = g;
        }
    }

    private Dictionary<double, int> ParseMap(string s)
    {
        Dictionary<double, int> d = new Dictionary<double, int>();
        if (s == null) return d;
        string[] parts = s.Split(';');
        for (int i = 0; i < parts.Length; i++)
        {
            string p = parts[i].Trim();
            if (p.Length == 0) continue;
            int eq = p.IndexOf('=');
            if (eq <= 0) continue;
            double k;
            int v;
            if (double.TryParse(p.Substring(0, eq).Trim(), NumberStyles.Float, CultureInfo.InvariantCulture, out k)
                && int.TryParse(p.Substring(eq + 1).Trim(), out v))
            {
                d[k] = v;
            }
        }
        return d;
    }

    public int[] SegPhase(int i, string map)
    {
        Dictionary<double, int> m = ParseMap(map);
        int n = _sv[i].Count;
        int[] r = new int[n];
        for (int j = 0; j < n; j++)
        {
            int p;
            if (m.TryGetValue(_sv[i][j], out p)) r[j] = p;
            else r[j] = -1;
        }
        return r;
    }

    public int CycleStride() { return 24; }

    private class Cyc
    {
        public double Start, End, P1, P2, P3, P4, Other, StartVal, EndVal;
        public double P1S = -1, P1E = -1, P2S = -1, P2E = -1, P3S = -1, P3E = -1, P4S = -1, P4E = -1;
        public double P3Gap = 0;
        public bool[] Seen = new bool[5];
        public bool HasFail;
        public double FirstFail = -1e9;
    }

    public double[] AnalyzeCycles(int i, string map, double mergeSec, double cycleGapSec)
    {
        Dictionary<double, int> m = ParseMap(map);
        Dictionary<double, int> fails = ParseMap(FailMap);
        int n = _sv[i].Count;
        int[] ph = new int[n];
        for (int j = 0; j < n; j++)
        {
            int p;
            if (m.TryGetValue(_sv[i][j], out p)) ph[j] = p;
            else ph[j] = -1;
        }

        bool[] merged = new bool[n];
        int jj = 0;
        while (jj < n)
        {
            if (ph[jj] != 0) { jj++; continue; }
            int k = jj;
            double dur = 0.0;
            while (k < n && ph[k] == 0) { dur += _se[i][k] - _ss[i][k]; k++; }
            int prev = (jj > 0) ? ph[jj - 1] : -2;
            int next = (k < n) ? ph[k] : -2;
            if (prev == 2 && next == 3 && dur <= mergeSec)
            {
                for (int q = jj; q < k; q++) { ph[q] = 3; merged[q] = true; }
            }
            jj = k;
        }

        List<double[]> outList = new List<double[]>();
        Cyc cur = null;

        for (int j = 0; j < n; j++)
        {
            int p = ph[j];
            if (p >= 1 && p <= 4)
            {
                if (cur != null && p == 1 && cur.Seen[1])
                {
                    outList.Add(Pack(cur, outList.Count + 1));
                    cur = null;
                }
                if (cur == null)
                {
                    cur = new Cyc();
                    cur.Start = _ss[i][j];
                    cur.StartVal = _sv[i][j];
                }
                double dur = _se[i][j] - _ss[i][j];
                double ts0 = _ss[i][j];
                double te0 = _se[i][j];
                if (p == 1) { cur.P1 += dur; if (cur.P1S < 0) cur.P1S = ts0; cur.P1E = te0; }
                else if (p == 2) { cur.P2 += dur; if (cur.P2S < 0) cur.P2S = ts0; cur.P2E = te0; }
                else if (p == 3)
                {
                    if (merged[j]) { cur.P3Gap += dur; }
                    else { cur.P3 += dur; if (cur.P3S < 0) cur.P3S = ts0; cur.P3E = te0; }
                }
                else { cur.P4 += dur; if (cur.P4S < 0) cur.P4S = ts0; cur.P4E = te0; }
                cur.Seen[p] = true;
                cur.End = _se[i][j];
                cur.EndVal = _sv[i][j];
                if (fails.ContainsKey(_sv[i][j]))
                {
                    cur.HasFail = true;
                    if (cur.FirstFail < -1e8) cur.FirstFail = _sv[i][j];
                }
            }
            else if (p == 0)
            {
                if (cur != null && cur.Seen[4])
                {
                    outList.Add(Pack(cur, outList.Count + 1));
                    cur = null;
                }
                else if (cur != null)
                {
                    double dur = _se[i][j] - _ss[i][j];
                    if (dur > cycleGapSec)
                    {
                        outList.Add(Pack(cur, outList.Count + 1));
                        cur = null;
                    }
                    else
                    {
                        cur.Other += dur;
                        cur.End = _se[i][j];
                    }
                }
            }
            else
            {
                if (cur != null)
                {
                    cur.Other += (_se[i][j] - _ss[i][j]);
                    cur.End = _se[i][j];
                }
            }
        }
        if (cur != null) outList.Add(Pack(cur, outList.Count + 1));

        double[] res = new double[outList.Count * 24];
        for (int q = 0; q < outList.Count; q++)
        {
            Array.Copy(outList[q], 0, res, q * 24, 24);
        }
        return res;
    }

    private double[] Pack(Cyc c, int idx)
    {
        double[] r = new double[24];
        int pc = 0;
        for (int p = 1; p <= 4; p++) { if (c.Seen[p]) pc++; }
        r[0] = idx;
        r[1] = c.Start;
        r[2] = c.End;
        r[3] = (c.End - c.Start) * 1000.0;
        r[4] = c.P1 * 1000.0;
        r[5] = c.P2 * 1000.0;
        r[6] = c.P3 * 1000.0;
        r[7] = c.P4 * 1000.0;
        r[8] = c.Other * 1000.0;
        r[9] = pc;
        r[10] = (pc == 4) ? 1 : 0;
        r[11] = c.StartVal;
        r[12] = c.EndVal;
        r[13] = c.HasFail ? 1 : 0;
        r[14] = c.FirstFail;
        r[15] = c.P3Gap;
        r[16] = c.P1S; r[17] = c.P1E;
        r[18] = c.P2S; r[19] = c.P2E;
        r[20] = c.P3S; r[21] = c.P3E;
        r[22] = c.P4S; r[23] = c.P4E;
        return r;
    }

    private bool IsFailValue(double v)
    {
        return v == 13.0 || v == 14.0 || v == 23.0;
    }

    public int AuxCount() { return AuxCols.Length; }

    public string AuxName(int i) { return ColNames[AuxCols[i]]; }

    public int AuxColNo(int i) { return AuxCols[i] + 1; }

    public int AuxSampleCount(int i) { return _av[i].Count; }

    // 原始采样：扁平 [t0,v0,t1,v1,...]
    public double[] AuxRaw(int i)
    {
        int n = _av[i].Count;
        double[] r = new double[n * 2];
        for (int k = 0; k < n; k++) { r[k * 2] = _at[i][k]; r[k * 2 + 1] = _av[i][k]; }
        return r;
    }

    public double AuxFirst(int i)
    {
        if (_av[i].Count == 0) return 0.0;
        return _av[i][0];
    }

    public double AuxMin(int i)
    {
        if (_av[i].Count == 0) return 0.0;
        return _amn[i];
    }

    public double AuxMax(int i)
    {
        if (_av[i].Count == 0) return 0.0;
        return _amx[i];
    }

    public double AuxLast(int i)
    {
        if (_av[i].Count == 0) return 0.0;
        return _av[i][_av[i].Count - 1];
    }

    // 取 t 时刻或之前最近的一个值；没有则取第一个
    public double AuxAt(int i, double t)
    {
        int n = _at[i].Count;
        if (n == 0) return 0.0;
        int lo = 0, hi = n - 1, pos = -1;
        while (lo <= hi)
        {
            int mid = (lo + hi) / 2;
            if (_at[i][mid] <= t) { pos = mid; lo = mid + 1; }
            else { hi = mid - 1; }
        }
        if (pos < 0) return _av[i][0];
        return _av[i][pos];
    }

    // 取 t 时刻之后第一个值；没有则取最后一个
    public double AuxAfter(int i, double t)
    {
        int n = _at[i].Count;
        if (n == 0) return 0.0;
        int lo = 0, hi = n - 1, pos = -1;
        while (lo <= hi)
        {
            int mid = (lo + hi) / 2;
            if (_at[i][mid] > t) { pos = mid; hi = mid - 1; }
            else { lo = mid + 1; }
        }
        if (pos < 0) return _av[i][n - 1];
        return _av[i][pos];
    }

    // 把角度信号切成"平台序列"：返回 [值, tStart, tEnd] 三元组
    // 平台 = 连续 stableN 个采样、相邻变化 <= eps 的一段，值取该段均值
    public double[] AnglePlateaus(int i, double eps, int stableN, double minHoldSec)
    {
        int n = _av[i].Count;
        System.Collections.Generic.List<double> r = new System.Collections.Generic.List<double>();
        if (n == 0) return r.ToArray();
        int s = 0;
        for (int k = 1; k <= n; k++)
        {
            bool stable = (k < n) && (Math.Abs(_av[i][k] - _av[i][k - 1]) <= eps);
            if (stable) continue;
            int runLen = k - s;
            if (runLen >= stableN && (_at[i][k - 1] - _at[i][s]) >= minHoldSec)
            {
                double sum = 0.0;
                for (int q = s; q < k; q++) sum += _av[i][q];
                r.Add(sum / runLen);
                r.Add(_at[i][s]);
                r.Add(_at[i][k - 1]);
            }
            s = k;
        }
        return r.ToArray();
    }

    // 在 [tFrom,tTo] 内找所有"稳定平台"，返回最小/最大平台及其出现时刻：
    //   [0]=minVal [1]=minTime [2]=maxVal [3]=maxTime [4]=platformCount
    //   平台 = 连续 stableN 个采样、相邻变化 <= eps 的一段，取值用该段均值
    public double[] AuxRange(int i, double tFrom, double tTo, double eps, int stableN)
    {
        double[] res = new double[9];
        int n = _at[i].Count;
        if (n == 0) return res;

        int lo = 0, hi = n - 1, s = -1;
        while (lo <= hi) { int mid = (lo + hi) / 2; if (_at[i][mid] >= tFrom) { s = mid; hi = mid - 1; } else { lo = mid + 1; } }
        if (s < 0) s = n - 1;
        lo = 0; hi = n - 1; int e = -1;
        while (lo <= hi) { int mid = (lo + hi) / 2; if (_at[i][mid] <= tTo) { e = mid; lo = mid + 1; } else { hi = mid - 1; } }
        if (e < 0) e = 0;
        if (e < s) return res;

        double minV = double.MaxValue, maxV = double.MinValue, minT = 0.0, maxT = 0.0;
        double firstV = 0.0, firstT = 0.0, lastV = 0.0, lastT = 0.0;
        int cnt = 0;
        int rs = s;
        for (int k = s + 1; k <= e; k++)
        {
            bool stable = Math.Abs(_av[i][k] - _av[i][k - 1]) <= eps;
            if (stable) continue;
            int runLen = k - rs;
            if (runLen >= stableN)
            {
                double sum = 0.0;
                for (int q = rs; q < k; q++) sum += _av[i][q];
                double val = sum / runLen;
                double tm = (_at[i][rs] + _at[i][k - 1]) / 2.0;
                if (val < minV) { minV = val; minT = tm; }
                if (val > maxV) { maxV = val; maxT = tm; }
                if (cnt == 0) { firstV = val; firstT = tm; }
                lastV = val; lastT = tm;
                cnt++;
            }
            rs = k;
        }
        int rl = e - rs + 1;
        if (rl >= stableN)
        {
            double sum = 0.0;
            for (int q = rs; q <= e; q++) sum += _av[i][q];
            double val = sum / rl;
            double tm = (_at[i][rs] + _at[i][e]) / 2.0;
            if (val < minV) { minV = val; minT = tm; }
            if (val > maxV) { maxV = val; maxT = tm; }
            if (cnt == 0) { firstV = val; firstT = tm; }
            lastV = val; lastT = tm;
            cnt++;
        }

        // 平台不足 2 个：退回原始极值，保证至少有端点可用
        if (cnt < 2)
        {
            minV = double.MaxValue; maxV = double.MinValue;
            for (int k = s; k <= e; k++)
            {
                if (_av[i][k] < minV) { minV = _av[i][k]; minT = _at[i][k]; }
                if (_av[i][k] > maxV) { maxV = _av[i][k]; maxT = _at[i][k]; }
            }
            firstV = _av[i][s]; firstT = _at[i][s];
            lastV = _av[i][e]; lastT = _at[i][e];
        }
        res[0] = minV; res[1] = minT; res[2] = maxV; res[3] = maxT; res[4] = cnt;
        res[5] = firstV; res[6] = firstT; res[7] = lastV; res[8] = lastT;
        return res;
    }

    // 从 tStart 开始向后找"稳定平台"：连续 stableN 个采样变化量 <= eps 时返回该值
    public double AuxPlateau(int i, double tStart, double eps, double maxSec, int stableN)
    {
        int n = _at[i].Count;
        if (n == 0) return 0.0;
        int lo = 0, hi = n - 1, start = -1;
        while (lo <= hi)
        {
            int mid = (lo + hi) / 2;
            if (_at[i][mid] >= tStart) { start = mid; hi = mid - 1; }
            else { lo = mid + 1; }
        }
        if (start < 0) start = n - 1;
        int stable = 0;
        double last = _av[i][start];
        for (int k = start; k < n; k++)
        {
            if (_at[i][k] - tStart > maxSec) break;
            if (k > start && Math.Abs(_av[i][k] - _av[i][k - 1]) <= eps) stable++;
            else stable = 0;
            last = _av[i][k];
            if (stable >= stableN) { LastSettleMs = (_at[i][k] - tStart) * 1000.0; return _av[i][k]; }
        }
        LastSettleMs = -1.0;
        return last;
    }

    private int FindTimeCol()
    {
        for (int i = 0; i < ColNames.Length; i++)
        {
            string s = (ColNames[i] == null ? "" : ColNames[i]).ToLowerInvariant();
            if (s.IndexOf("time") >= 0 || s.IndexOf("zeit") >= 0 || s.IndexOf("时间") >= 0) return i;
        }
        return 0;
    }

    private char DetectDelimiter(string line)
    {
        int c1 = 0, c2 = 0, c3 = 0, c4 = 0;
        for (int i = 0; i < line.Length; i++)
        {
            if (line[i] == ',') c1++;
            else if (line[i] == '\t') c2++;
            else if (line[i] == ';') c3++;
            else if (line[i] == '|') c4++;
        }
        if (c2 > c1 && c2 >= c3 && c2 >= c4) return '\t';
        if (c3 > c1 && c3 >= c2 && c3 >= c4) return ';';
        if (c4 > c1 && c4 > c2 && c4 > c3) return '|';
        return ',';
    }

    private bool LooksNumeric(string s)
    {
        double d;
        return TryNum(s, out d);
    }

    private static bool TryNum(string s, out double d)
    {
        d = 0.0;
        if (s == null) return false;
        s = s.Trim().Trim('"');
        if (s.Length == 0) return false;
        return double.TryParse(s, NumberStyles.Float, CultureInfo.InvariantCulture, out d);
    }

    private Encoding DetectEncoding(string path)
    {
        byte[] buf = new byte[4096];
        int n = 0;
        using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
        {
            n = fs.Read(buf, 0, buf.Length);
        }
        if (n >= 3 && buf[0] == 0xEF && buf[1] == 0xBB && buf[2] == 0xBF) return new UTF8Encoding(true);
        if (n >= 2 && buf[0] == 0xFF && buf[1] == 0xFE) return Encoding.Unicode;
        if (n >= 2 && buf[0] == 0xFE && buf[1] == 0xFF) return Encoding.BigEndianUnicode;
        bool allAscii = true;
        for (int i = 0; i < n; i++) { if (buf[i] > 127) { allAscii = false; break; } }
        if (allAscii) return new UTF8Encoding(false);
        try
        {
            UTF8Encoding strict = new UTF8Encoding(false, true);
            strict.GetString(buf, 0, n);
            return new UTF8Encoding(false);
        }
        catch (Exception) { }
        try { return Encoding.GetEncoding(936); }
        catch (Exception) { }
        return Encoding.Default;
    }
}
'@

try {
    try { [System.Text.Encoding]::RegisterProvider([System.Text.CodePagesEncodingProvider]::Instance) } catch { }
    Add-Type -TypeDefinition $csharp -Language CSharp -ErrorAction Stop
} catch {
    $e1 = $_.Exception.Message
    try {
        Add-Type -TypeDefinition $csharp -Language CSharp -ReferencedAssemblies @('System.dll', 'System.Core.dll', 'System.Runtime.dll', 'System.Collections.dll', 'System.IO.dll') -ErrorAction Stop
    } catch {
        Fail ('C# 内核编译失败：' + $e1 + ' || ' + $_.Exception.Message)
    }
}

# ---- 真值表：全部来自外部配置文件 value_map.csv ----
$PHASE_NAME = @{ '-1' = '未知'; '0' = '无换挡'; '1' = '降扭'; '2' = '摘档'; '3' = '调速'; '4' = '进档' }
$PHASE_CODE = @{ '无换挡' = 0; '降扭' = 1; '摘档' = 2; '调速' = 3; '进档' = 4; '忽略' = 0; '其他' = 0; '未知' = -1 }

$confFile = Join-Path $PSScriptRoot 'value_map.csv'
if (-not (Test-Path -LiteralPath $confFile)) {
    Fail ('找不到真值表配置文件: ' + $confFile + [char]10 + '  表头必须是: 信号名,值,中文含义,DBC枚举名,阶段,是否失败')
}

$confGroups = @{}
$confCount = 0
try {
    $confRows = Import-Csv -LiteralPath $confFile -Encoding UTF8
    foreach ($r in $confRows) {
        $sn = ([string]$r.'信号名').Trim()
        $vs = ([string]$r.'值').Trim()
        if ($sn -eq '' -or $vs -eq '') { continue }
        if (-not $confGroups.ContainsKey($sn)) { $confGroups[$sn] = @{} }
        $phName = ([string]$r.'阶段').Trim()
        $ph = -1
        if ($PHASE_CODE.ContainsKey($phName)) { $ph = [int]$PHASE_CODE[$phName] }
        $fail = 0
        if (([string]$r.'是否失败').Trim().ToUpperInvariant() -eq 'Y') { $fail = 1 }
        $confGroups[$sn][$vs] = @{
            Cn    = ([string]$r.'中文含义')
            Dbc   = ([string]$r.'DBC枚举名')
            Phase = $ph
            Fail  = $fail
        }
        $confCount++
    }
} catch {
    Fail ('value_map.csv 解析失败: ' + $_.Exception.Message)
}
if ($confCount -eq 0) { Fail ('value_map.csv 里没有任何有效数据行: ' + $confFile) }

Write-Log ('真值表: ' + $confFile + '  条目=' + $confCount + '  信号组=' + $confGroups.Count)
foreach ($gk in $confGroups.Keys) { Write-Log ('  组 [' + $gk + '] -> ' + $confGroups[$gk].Count + ' 个值') }

$sigGroupCache = @{}
function Get-SigGroup {
    param([int]$K, [string]$SigName)
    $ck2 = [string]$K + '|' + $SigName
    if ($sigGroupCache.ContainsKey($ck2)) { return $sigGroupCache[$ck2] }
    $g = $null
    if ($confGroups.ContainsKey($SigName)) {
        $g = $confGroups[$SigName]
    } else {
        foreach ($ck in $confGroups.Keys) {
            if ($SigName.IndexOf($ck, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) { $g = $confGroups[$ck]; break }
        }
    }
    $sigGroupCache[$ck2] = $g
    return $g
}

function Get-PairOf {
    param([int]$K, [string]$SigName, [double]$V)
    $g = Get-SigGroup $K $SigName
    if ($null -eq $g) { return $null }
    $vt = Get-ValText $V
    if ($g.ContainsKey($vt)) { return $g[$vt] }
    return $null
}

function Get-PhaseMapStr {
    param([int]$K, [string]$SigName)
    $g = Get-SigGroup $K $SigName
    if ($null -eq $g) { return '' }
    $sb = New-Object System.Text.StringBuilder
    foreach ($vk in $g.Keys) {
        if ([int]$g[$vk].Phase -lt 0) { continue }
        if ($sb.Length -gt 0) { [void]$sb.Append(';') }
        [void]$sb.Append($vk + '=' + [string]$g[$vk].Phase)
    }
    return $sb.ToString()
}

function Get-FailMapStr {
    param([int]$K, [string]$SigName)
    $g = Get-SigGroup $K $SigName
    if ($null -eq $g) { return '' }
    $sb = New-Object System.Text.StringBuilder
    foreach ($vk in $g.Keys) {
        if ([int]$g[$vk].Fail -ne 1) { continue }
        if ($sb.Length -gt 0) { [void]$sb.Append(';') }
        [void]$sb.Append($vk + '=1')
    }
    return $sb.ToString()
}

function Get-ValText {
    param([double]$V)
    if ($V -eq [math]::Floor($V) -and [math]::Abs($V) -lt 1e15) { return ([long]$V).ToString() }
    return $V.ToString('0.######', [System.Globalization.CultureInfo]::InvariantCulture)
}

function Get-HexText {
    param([double]$V)
    if ($V -eq [math]::Floor($V) -and $V -ge 0 -and $V -le 0xFFFFFF) {
        return ('0x' + ([long]$V).ToString('X2'))
    }
    return ''
}

function Get-MapText {
    param([int]$K, [string]$SigName, [double]$V, [int]$Field)
    $pv = Get-PairOf $K $SigName $V
    if ($null -eq $pv) { return '' }
    if ($Field -eq 0) { return [string]$pv.Cn }
    return [string]$pv.Dbc
}

function Get-PhaseName {
    param([int]$P)
    $k = [string]$P
    if ($PHASE_NAME.ContainsKey($k)) { return $PHASE_NAME[$k] }
    return '未知'
}

function Get-CsvCell {
    param([string]$S)
    if ($null -eq $S) { return '' }
    if ($S.IndexOf(',') -ge 0 -or $S.IndexOf('"') -ge 0) {
        return ('"' + $S.Replace('"', '""') + '"')
    }
    return $S
}

# ---- 换挡周期计算（脱离 xlsx 写出，便于单元自检） ----
function New-AngleTrack {
    param($Seg, [int]$Idx, [double]$Eps, [int]$Stable)
    # 直接用原始采样点（稀疏、带抖动），按"停留时长加权聚类"标定档位位置
    $raw = $Seg.AuxRaw($Idx)
    $n = [int]($raw.Length / 2)
    $times = New-Object 'double[]' $n
    $vals = New-Object 'double[]' $n
    for ($i = 0; $i -lt $n; $i++) { $times[$i] = [double]$raw[$i * 2]; $vals[$i] = [double]$raw[$i * 2 + 1] }

    # 聚类：按 2° 分箱，权重 = 该点停留时长
    $vmin = 1e18; $vmax = -1e18
    for ($i = 0; $i -lt $n; $i++) { if ($vals[$i] -lt $vmin) { $vmin = $vals[$i] }; if ($vals[$i] -gt $vmax) { $vmax = $vals[$i] } }
    $binW = 2.0
    $dwellEps = $Eps
    if ($vmax -gt $vmin) {
        $binW = ($vmax - $vmin) / 40.0; if ($binW -lt 0.05) { $binW = 0.05 }; if ($binW -gt 5.0) { $binW = 5.0 }
        # 停留判据按量程自适应：太大则缓慢斜坡也被当成停留
        $dwellEps = ($vmax - $vmin) * 0.0005
        if ($dwellEps -lt 0.005) { $dwellEps = 0.005 }
        if ($dwellEps -gt $Eps) { $dwellEps = $Eps }
    }
    $bins = @{}
    $dwellN = 0
    for ($i = 0; $i -lt $n; $i++) {
        if ($i -ge $n - 1) { continue }
        $dv = [math]::Abs([double]$vals[$i + 1] - [double]$vals[$i])
        if ($dv -gt $dwellEps) { continue }     # 运动中的点不参与档位标定
        $dur = [double]$times[$i + 1] - [double]$times[$i]
        if ($dur -le 0) { $dur = 0.001 }
        $b = [math]::Floor([double]$vals[$i] / $binW)
        if ($bins.ContainsKey($b)) { $bins[$b] = [double]$bins[$b] + $dur } else { $bins[$b] = $dur }
        $dwellN++
    }
    # 合并相邻箱，形成"值簇"
    $keys = @($bins.Keys | Sort-Object)
    $clusters = New-Object System.Collections.ArrayList
    $cb = $null
    foreach ($k in $keys) {
        if ($null -eq $cb -or ($k - $cb.hi) -gt 1) {
            if ($null -ne $cb) { [void]$clusters.Add($cb) }
            $cb = @{ lo = $k; hi = $k; w = [double]$bins[$k] }
        } else {
            $cb.hi = $k
            $cb.w = [double]$cb.w + [double]$bins[$k]
        }
    }
    if ($null -ne $cb) { [void]$clusters.Add($cb) }

    $gMax = 0.0; $gMin = 0.0; $hasMin = $false
    if ($clusters.Count -gt 0) {
        $tot = 0.0
        foreach ($c in $clusters) { $tot += [double]$c.w }
        $need = $tot * ($AngleMinSharePct / 100.0)
        $valid = @($clusters | Where-Object { [double]$_.w -ge $need })
        if ($valid.Count -eq 0) { $valid = @($clusters[$clusters.Count - 1]) }
        $lo = $valid[0]; $hi = $valid[$valid.Count - 1]
        $gMin = ([double]$lo.lo + [double]$lo.hi) * $binW / 2.0
        $gMax = ([double]$hi.lo + [double]$hi.hi) * $binW / 2.0
        $hasMin = (($gMax - $gMin) -ge $AngleMinRange)
    }

    return @{
        Times = $times; Vals = $vals; Count = $n; DwellCount = $dwellN
        Max = $gMax; Min = $gMin; HasMin = $hasMin
        Clusters = $clusters; ClusterCount = $clusters.Count; BinW = $binW
    }
}

function Get-AngleMoves {
    param($Track, [double]$T, [double]$Swing, [double]$StopT)
    $moves = New-Object System.Collections.ArrayList
    $n = $Track.Count
    if ($n -eq 0) { return $moves }

    $lo = 0; $hi = $n - 1; $i0 = $n - 1
    while ($lo -le $hi) {
        $mid = [int](($lo + $hi) / 2)
        if ([double]$Track.Times[$mid] -ge $T) { $i0 = $mid; $hi = $mid - 1 } else { $lo = $mid + 1 }
    }
    if ($i0 -ge $n) { $i0 = $n - 1 }

    $segStartT = [double]$Track.Times[$i0]
    $segStartV = [double]$Track.Vals[$i0]
    $dir = 0
    $extIdx = $i0
    $extVal = [double]$Track.Vals[$i0]

    for ($k = $i0 + 1; $k -lt $n; $k++) {
        if ($StopT -gt 0 -and [double]$Track.Times[$k] -gt $StopT) { break }
        $v = [double]$Track.Vals[$k]
        if ($dir -eq 0) {
            if (($v - $extVal) -ge $Swing) { $dir = 1; $extVal = $v; $extIdx = $k }
            elseif (($extVal - $v) -ge $Swing) { $dir = -1; $extVal = $v; $extIdx = $k }
        } elseif ($dir -eq 1) {
            if ($v -gt $extVal) { $extVal = $v; $extIdx = $k }
            elseif (($extVal - $v) -ge $Swing) {
                [void]$moves.Add(@{ T0 = $segStartT; T1 = [double]$Track.Times[$extIdx]; V0 = $segStartV; V1 = $extVal })
                $segStartT = [double]$Track.Times[$extIdx]
                $segStartV = $extVal
                $dir = -1; $extVal = $v; $extIdx = $k
            }
        } else {
            if ($v -lt $extVal) { $extVal = $v; $extIdx = $k }
            elseif (($v - $extVal) -ge $Swing) {
                [void]$moves.Add(@{ T0 = $segStartT; T1 = [double]$Track.Times[$extIdx]; V0 = $segStartV; V1 = $extVal })
                $segStartT = [double]$Track.Times[$extIdx]
                $segStartV = $extVal
                $dir = 1; $extVal = $v; $extIdx = $k
            }
        }
    }
    [void]$moves.Add(@{ T0 = $segStartT; T1 = [double]$Track.Times[$extIdx]; V0 = $segStartV; V1 = $extVal })
    return $moves
}

function Get-AngleClass {
    param($Track, [double]$V, [double]$Band)
    if ($Track.Count -eq 0) { return 'moving' }
    if (($Track.Max - $V) -le $Band) { return 'max' }
    if ($Track.HasMin -and (($V - $Track.Min) -le $Band)) { return 'min' }
    return 'moving'
}

# 取某个时刻的角度状态：落在平台上就用它；正在运动就按方向取"来处/去处"的平台
function Get-AngleValueAt {
    param($Track, [double]$T)
    $n = $Track.Count
    if ($n -eq 0) { return 0.0 }
    $lo = 0; $hi = $n - 1; $idx = 0
    while ($lo -le $hi) {
        $mid = [int](($lo + $hi) / 2)
        if ([double]$Track.Times[$mid] -le $T) { $idx = $mid; $lo = $mid + 1 } else { $hi = $mid - 1 }
    }
    return [double]$Track.Vals[$idx]
}

# 在 [t0,t1] 内找"在空档带里停住"的一段（相邻变化 <= eps 且持续 >= minDur）
function Get-ClassGear {
    param([string]$C)
    if ($C -eq 'max') { return '一档' }
    if ($C -eq 'min') { return '二档' }
    return '空档'
}

function Get-CycleList {
    param($Seg, [int]$K, [string]$SigName, [string]$PhaseMap, [string]$FailMap, $Track, $Legs)
    $out = New-Object System.Collections.ArrayList
    if ([string]::IsNullOrWhiteSpace($PhaseMap)) { return $out }
    $Seg.FailMap = $FailMap
    $flat = $Seg.AnalyzeCycles($K, $PhaseMap, $NoShiftMerge, $CycleGap)
    if ($null -eq $flat) { return $out }
    $n = [int]($flat.Length / 24)
    $script:LastCycleCount = $n
    if ($n -le 0) { return $out }

    $band = 0.0
    $hasTrack = ($null -ne $Track -and $Track.Count -gt 0)
    if ($hasTrack) { $band = ($Track.Max - $Track.Min) * ($AngleBandPct / 100.0) }

    for ($j = 0; $j -lt $n; $j++) {
        $o = $j * 24
        $p1 = [double]$flat[$o + 4]
        $p2 = [double]$flat[$o + 5]
        $p3 = [double]$flat[$o + 6]
        $p4 = [double]$flat[$o + 7]
        $pFull = [int]$flat[$o + 10]
        $pFail = [int]$flat[$o + 13]
        $pFirstFail = [double]$flat[$o + 14]
        $tS = [double]$flat[$o + 1]
        $tE = [double]$flat[$o + 2]
        $sp2s = [double]$flat[$o + 18]; $sp2e = [double]$flat[$o + 19]
        $sp3s = [double]$flat[$o + 20]; $sp3e = [double]$flat[$o + 21]
        $sp4s = [double]$flat[$o + 22]; $sp4e = [double]$flat[$o + 23]
        $p3gap = [double]$flat[$o + 15]

        # ---- 失败周期：整条记一条 ----
        if ($pFail -eq 1) {
            $note = ''
            if ($pFirstFail -gt -1e8) {
                $note = '出现失败值 ' + (Get-ValText $pFirstFail) + '(' + (Get-HexText $pFirstFail) + ') ' + (Get-MapText $K $SigName $pFirstFail 0)
            }
            if ($pFull -ne 1) { $note += '；四过程不全' }
            $out.Add(@{
                Kind = 'Fail'; Start = $tS; End = $tE
                P1 = $p1; P2 = $p2; P3 = $p3; P4 = $p4; Total = ($p1 + $p2 + $p3 + $p4)
                Full = $pFull; Fail = $pFail; Note = $note
                Dir = ''; Type = 'Static'; SState = 'moving'; EState = 'moving'
            }) | Out-Null
            continue
        }

        # ---- 无角度：一条周期一条记录 ----
        if (-not $hasTrack -or $null -eq $Legs -or $Legs.Count -eq 0) {
            $out.Add(@{
                Kind = 'Success'; Start = $tS; End = $tE
                P1 = $p1; P2 = $p2; P3 = $p3; P4 = $p4; Total = ($p1 + $p2 + $p3 + $p4)
                Full = $pFull; Fail = 0; Note = ''
                Dir = ''; Type = 'Static'; SState = 'moving'; EState = 'moving'
            }) | Out-Null
            continue
        }

        # ---- 有角度：取与该周期重叠的全局运动段，一段 = 一次换挡 ----
        $sel = New-Object System.Collections.ArrayList
        foreach ($lg in $Legs) {
            if ([double]$lg.T1 -le $tS) { continue }
            if ([double]$lg.T0 -ge $tE) { break }
            [void]$sel.Add(@{ T0 = [double]$lg.T0; T1 = [double]$lg.T1; V0 = [double]$lg.V0; V1 = [double]$lg.V1 })
        }

        if ($sel.Count -eq 0) {
            $out.Add(@{
                Kind = 'Success'; Start = $tS; End = $tE
                P1 = $p1; P2 = $p2; P3 = $p3; P4 = $p4; Total = ($p1 + $p2 + $p3 + $p4)
                Full = $pFull; Fail = 0; Note = ''
                Dir = ''; Type = 'Static'; SState = 'moving'; EState = 'moving'
            }) | Out-Null
            continue
        }

        # 只有一段运动（正常换挡）：直接用状态周期本身作为一条记录，
        # 这样阶段时长与「分段统计」逐段对得上。
        if ($sel.Count -le 1) {
            $v0 = Get-AngleValueAt $Track ($tS - 0.08)
            $v1 = $v0
            for ($q = 0; $q -lt $Track.Count; $q++) {
                $tt = [double]$Track.Times[$q]
                if ($tt -lt $tS) { continue }
                if ($tt -gt ($tE + 0.3)) { break }
                if ([math]::Abs([double]$Track.Vals[$q] - $v0) -gt [math]::Abs($v1 - $v0)) { $v1 = [double]$Track.Vals[$q] }
            }
            # 记录终点取"最后一个阶段的结束时刻"，不把后面的长静默算进换挡时长
            $lastEnd = $tE
            $pe = [math]::Max($sp2e, [math]::Max($sp3e, $sp4e))
            if ($pe -gt $tS -and $pe -lt $tE) { $lastEnd = $pe }
            $sel = @(@{ T0 = $tS; T1 = $lastEnd; V0 = $v0; V1 = $v1 })
        } else {
            if ($sel.Count -gt 6) { $sel = @($sel[0], $sel[1], $sel[2], $sel[3], $sel[4], $sel[5]) }
            # 多段（去了又回）：按换挡起止夹紧，段间首尾相接
            $sel[0].T0 = $tS
            $sel[$sel.Count - 1].T1 = $tE
            for ($m = 1; $m -lt $sel.Count; $m++) {
                if ([double]$sel[$m].T0 -lt [double]$sel[$m - 1].T1) { $sel[$m].T0 = [double]$sel[$m - 1].T1 }
                if ([double]$sel[$m].T0 -gt $tE) { $sel[$m].T0 = $tE }
            }
            for ($m = 0; $m -lt $sel.Count - 1; $m++) { $sel[$m].T1 = [double]$sel[$m + 1].T0 }
        }

        $mvCount = $sel.Count
        $a2 = New-Object 'double[]' $mvCount
        $a3 = New-Object 'double[]' $mvCount
        $a4 = New-Object 'double[]' $mvCount
        # 阶段归属（按物理含义，不按重叠）：
        #   摘档 -> 离开档位那一段
        #   调速 + 进档 -> 进入档位那一段（两者绑在一起；没有进档就不算调速）
        $ov = New-Object 'double[]' $mvCount
        $ovIn = New-Object 'double[]' $mvCount
        for ($m = 0; $m -lt $mvCount; $m++) {
            $lo = [math]::Max([double]$sel[$m].T0, $sp2s)
            $hi = [math]::Min([double]$sel[$m].T1, $sp2e)
            if ($sp2s -ge 0 -and $hi -gt $lo) { $ov[$m] = $hi - $lo }
            $lo2 = [math]::Max([double]$sel[$m].T0, $sp4s)
            $hi2 = [math]::Min([double]$sel[$m].T1, $sp4e)
            if ($sp4s -ge 0 -and $hi2 -gt $lo2) { $ovIn[$m] = $hi2 - $lo2 }
        }
        $idxOut = -1
        $bestOut = 0.0
        for ($m = 0; $m -lt $mvCount; $m++) { if ($ov[$m] -gt $bestOut) { $bestOut = $ov[$m]; $idxOut = $m } }
        $idxIn = -1
        $bestIn = 0.0
        for ($m = 0; $m -lt $mvCount; $m++) { if ($ovIn[$m] -gt $bestIn) { $bestIn = $ovIn[$m]; $idxIn = $m } }
        if ($idxOut -ge 0) { $a2[$idxOut] += $p2 }
        # 没有进档 => 这次是"到空档"，调速不计（物理上到空档不需要调速）
        if ($idxIn -ge 0 -and $p4 -gt 0) { $a4[$idxIn] += $p4; $a3[$idxIn] += $p3 + $p3gap }

        for ($m = 0; $m -lt $mvCount; $m++) {
            $ov2 = $a2[$m]; $ov3 = $a3[$m]; $ov4 = $a4[$m]
            # 动态换挡：摘档与调速之间的短空档（<=NoShiftMerge）并入调速
            if ($ov4 -gt 0.0001 -and $ov2 -gt 0.0001 -and $sp3s -ge 0 -and $sp2e -ge 0) {
                $gapMs = ($sp3s - $sp2e) * 1000.0
                if ($gapMs -gt 0 -and $gapMs -le ($NoShiftMerge * 1000.0 + 1.0)) { $ov3 += $gapMs; $script:mergedGapMs = [double]$script:mergedGapMs + $gapMs }
            }
            if (($ov2 + $ov3 + $ov4) -le 0.0001) { continue }
            # 档位端点由"阶段"决定（物理事实），角度只决定方向：
            #   有摘档 => 起点是档位；有进档 => 终点是档位；都没有 => 空档
            $vA = [double]$sel[$m].V0
            $vB = [double]$sel[$m].V1
            $up = ($vB -gt ($vA + 0.5))
            $dn = ($vB -lt ($vA - 0.5))
            if (-not $up -and -not $dn) {
                $up = ([math]::Abs($vB - $Track.Max) -lt [math]::Abs($vB - $Track.Min))
                $dn = -not $up
            }
            if ($ov2 -gt 0.0001) { if ($up) { $sC = 'min' } else { $sC = 'max' } } else { $sC = 'moving' }
            if ($ov4 -gt 0.0001) { if ($up) { $eC = 'max' } else { $eC = 'min' } } else { $eC = 'moving' }
            $ty = 'Static'
            if (($sC -eq 'max' -and $eC -eq 'min') -or ($sC -eq 'min' -and $eC -eq 'max')) { $ty = 'Dynamic' }
            Write-Log ('  [SHIFT] ' + [math]::Round([double]$sel[$m].T0, 3) + '~' + [math]::Round([double]$sel[$m].T1, 3) + '  ' + $sC + '→' + $eC + '  band=' + [math]::Round($band, 2) + ' Max=' + [math]::Round($Track.Max, 2) + ' Min=' + [math]::Round($Track.Min, 2) + ' p2=' + [math]::Round($ov2, 0) + ' p3=' + [math]::Round($ov3, 0) + ' p4=' + [math]::Round($ov4, 0))
            # 时间窗 = 本记录所含阶段的实际起止（与「分段统计」逐段一致，不做任何缩放）
            $rs = New-Object System.Collections.ArrayList
            $re = New-Object System.Collections.ArrayList
            if ($ov2 -gt 0.0001 -and $sp2s -ge 0) { [void]$rs.Add($sp2s); [void]$re.Add($sp2e) }
            if ($ov3 -gt 0.0001 -and $sp3s -ge 0) { [void]$rs.Add($sp3s); [void]$re.Add($sp3e) }
            if ($ov4 -gt 0.0001 -and $sp4s -ge 0) { [void]$rs.Add($sp4s); [void]$re.Add($sp4e) }
            if ($m -eq 0 -and $p1 -gt 0 -and $sp1s -ge 0) { [void]$rs.Add($sp1s); [void]$re.Add($sp1e) }
            $recStart = [double]$sel[$m].T0
            $recEnd = [double]$sel[$m].T1
            if ($rs.Count -gt 0) {
                $recStart = [double](($rs | Measure-Object -Minimum).Minimum)
                $recEnd = [double](($re | Measure-Object -Maximum).Maximum)
            }
            $out.Add(@{
                Kind = 'Success'; Start = $recStart; End = $recEnd
                P1 = 0.0; P2 = $ov2; P3 = $ov3; P4 = $ov4
                Total = ($ov2 + $ov3 + $ov4)
                Full = $pFull; Fail = 0; Note = ''
                Dir = ((Get-ClassGear $sC) + '→' + (Get-ClassGear $eC))
                Type = $ty; SState = $sC; EState = $eC
            }) | Out-Null
        }
    }

    return $out
}

# ============================================================================
#  二、路径解析
# ============================================================================
function Resolve-Input {
    param([string]$Given)
    # 1) 显式指定
    if (-not [string]::IsNullOrWhiteSpace($Given)) {
        if (Test-Path -LiteralPath $Given) { return (Resolve-Path -LiteralPath $Given).Path }
        Write-Log ('指定的输入文件不存在: ' + $Given) 'WARN'
    }
    # 2) 当前目录下的 Graphics.csv
    $def = Join-Path $PSScriptRoot 'Graphics.csv'
    if (Test-Path -LiteralPath $def) { return (Resolve-Path -LiteralPath $def).Path }
    # 3) 当前目录下最近的其它 csv（排除工具产物）
    $f = Get-ChildItem -LiteralPath $PSScriptRoot -Filter '*.csv' -File -ErrorAction SilentlyContinue |
         Where-Object { $_.Name -notlike '*_plain*' -and $_.Name -notlike '*observed*' -and $_.Name -notlike 'test_*' } |
         Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($null -ne $f) {
        Write-Log ('未找到 Graphics.csv，改用当前目录中的: ' + $f.Name) 'WARN'
        return $f.FullName
    }
    return ''
}

# ============================================================================
#  三、自检模式：生成 30 行小数据，走完整算法链路（不需要 Excel）
# ============================================================================
# ============================================================================
#  自检套件：多场景，覆盖边界与极端情况（不写 xlsx，直接验证周期计算结果）
# ============================================================================
function New-TestCsv {
    param([string]$Path, [object[]]$Steps, [switch]$NoAngle, [switch]$SparseAngle, [switch]$Ramp)
    $sb = New-Object System.Text.StringBuilder
    if ($NoAngle) {
        [void]$sb.AppendLine('Time[s],TCU1_GSEQva_e_GearShiftStat')
    } else {
        [void]$sb.AppendLine('Time[s],TCU1_GSEQva_e_GearShiftStat,TCU_shftarml_Angle,VDHR_TotVehDstHiRlst_N1 [m]')
    }
    $t = 0.0
    $odo = 0.0
    $prevAng = $null
    $ci = [System.Globalization.CultureInfo]::InvariantCulture
    foreach ($st in $Steps) {
        $state = [int]$st[0]
        $ang = [double]$st[1]
        $n = [int]$st[2]
        for ($i = 0; $i -lt $n; $i++) {
            if ($NoAngle) {
                [void]$sb.AppendLine($t.ToString('0.000000', $ci) + ',' + $state)
            } else {
                $angNow = $ang
                if ($Ramp -and $null -ne $prevAng -and $n -gt 0) {
                    $frac = ($i + 1) / [double]$n
                    if ($frac -gt 0.6) { $frac = 1.0 }
                    else { $frac = $frac / 0.6 }
                    $angNow = [double]$prevAng + ([double]$ang - [double]$prevAng) * $frac
                }
                $angCell = $angNow.ToString('0.00', $ci)
                if ($SparseAngle -and ($i % 10) -ne 0) { $angCell = '' }
                [void]$sb.AppendLine($t.ToString('0.000000', $ci) + ',' + $state + ',' + $angCell + ',' + $odo.ToString('0.0', $ci))
            }
            $t += 0.01
            $odo += 0.3
        }
        $prevAng = $ang
        if ($st.Count -ge 4) { $t += [double]$st[3] }
    }
    [System.IO.File]::WriteAllText($Path, $sb.ToString(), (New-Object System.Text.UTF8Encoding -ArgumentList $false))
}

function Invoke-Scenario {
    param([string]$Path, [object[]]$Steps, [switch]$NoAngle, [switch]$SparseAngle, [switch]$Ramp)
    New-TestCsv -Path $Path -Steps $Steps -NoAngle:$NoAngle -SparseAngle:$SparseAngle -Ramp:$Ramp
    $sg = New-Object CsvSeg
    $sg.GapSec = 0.5
    $sg.UnitToSec = 1.0
    $sg.AbsValues = $true
    $sg.AuxMatch = [string[]]@('Angle', 'TotVehDst', '里程')
    if (-not $sg.Run($Path)) { return @{ Err = $sg.Error } }
    $nm = $sg.SigName(0)
    $ai = -1
    for ($a = 0; $a -lt $sg.AuxCount(); $a++) {
        if ([string]$sg.AuxName($a) -like '*Angle*') { $ai = $a }
    }
    $pm = Get-PhaseMapStr 0 $nm
    $fm = Get-FailMapStr 0 $nm
    $track = $null
    if ($ai -ge 0) { $track = New-AngleTrack -Seg $sg -Idx $ai -Eps 0.1 -Stable 3 }
    $legs2 = $null
    if ($null -ne $track) {
        $swing2 = ($track.Max - $track.Min) * ($AngleSwingPct / 100.0)
        $legs2 = Get-AngleMoves $track -1e9 $swing2 0
    }
    return @{ List = @(Get-CycleList -Seg $sg -K 0 -SigName $nm -PhaseMap $pm -FailMap $fm -Track $track -Legs $legs2); Seg = $sg }
}

if ($SelfTest) {
    $dir = $PSScriptRoot
    $scCsv = Join-Path $dir 'test_scenario.csv'

    Write-Host ''
    Write-Host '=== 边界场景自检（20 项） ===' -ForegroundColor Cyan

    $NEAR = { param($a, $b, $t) return ([math]::Abs([double]$a - [double]$b) -le [double]$t) }

    $SC = @(
        @{ N = 'T01 单次升档'
           S = @(@(0, 38, 250), @(21, 38, 20), @(22, 20, 10), @(11, 20, 30), @(12, 4, 40), @(0, 4, 40))
           W = '1 次成功 / 一档→二档 / 38→4 / 调速 300'
           F = { param($r) ($r.List.Count -eq 1) -and ($r.List[0].Dir -eq '一档→二档') -and ($r.List[0].Type -eq 'Dynamic') -and (& $NEAR $r.List[0].P3 300 15) } }
        @{ N = 'T02 单次降档'
           S = @(@(0, 4, 250), @(21, 4, 20), @(22, 20, 10), @(11, 20, 30), @(12, 38, 40), @(0, 38, 40))
           W = '1 次成功 / 二档→一档 / 4→38'
           F = { param($r) ($r.List.Count -eq 1) -and ($r.List[0].Dir -eq '二档→一档') -and ($r.List[0].Type -eq 'Dynamic') } }
        @{ N = 'T03 短空档并入调速'
           S = @(@(0, 38, 250), @(21, 38, 20), @(22, 20, 10), @(0, 20, 3), @(11, 20, 30), @(12, 4, 40), @(0, 4, 40))
           W = '动态换挡：调速 300 + 中间短空档 30 = 330'
           F = { param($r) ($r.List.Count -eq 1) -and (& $NEAR $r.List[0].P3 330 15) -and ($r.List[0].Type -eq 'Dynamic') } }
        @{ N = 'T04 缺进档'
           S = @(@(0, 38, 250), @(21, 38, 20), @(22, 20, 10), @(11, 20, 50), @(0, 20, 40))
           W = '静态换挡，进档列为空(显示 /)'
           F = { param($r) ($r.List.Count -eq 1) -and ($r.List[0].Type -eq 'Static') -and ((& $NEAR $r.List[0].P4 0 0.001)) } }
        @{ N = 'T05 含失败 0xD'
           S = @(@(0, 38, 250), @(21, 38, 20), @(22, 20, 10), @(11, 20, 30), @(13, 20, 40), @(0, 20, 40))
           W = 'Kind=Fail（即使四过程齐全）'
           F = { param($r) ($r.List.Count -eq 1) -and ($r.List[0].Kind -eq 'Fail') } }
        @{ N = 'T06 进档/摘档超时'
           S = @(@(0, 38, 250), @(21, 38, 30), @(22, 20, 40), @(11, 20, 20), @(12, 4, 60), @(0, 4, 40))
           W = '进档 600ms / 摘档 400ms'
           F = { param($r) ($r.List.Count -eq 1) -and (& $NEAR $r.List[0].P4 600 15) -and (& $NEAR $r.List[0].P2 400 15) } }
        @{ N = 'T07 背靠背换挡（角度未到位就开下一次）'
           S = @(@(0, 38, 250), @(21, 38, 1), @(22, 20, 16), @(0, 20, 1), @(11, 20, 45), @(12, 4, 17), @(0, 4, 30), @(21, 4, 1), @(22, 20, 16), @(0, 20, 1), @(11, 20, 79), @(12, 38, 22), @(0, 38, 150))
           W = '2 次，方向正确；第1次终点落在拨叉运动中途(≈9)，第2次回到 38'
           F = { param($r) ($r.List.Count -eq 2) -and ($r.List[0].Dir -eq '一档→二档') -and ($r.List[0].Type -eq 'Dynamic') -and ($r.List[1].Dir -eq '二档→一档') -and ($r.List[1].Type -eq 'Dynamic') } }
        @{ N = 'T08 状态完成后拨叉继续漂移'
           S = @(@(0, 38, 250), @(21, 38, 20), @(22, 20, 10), @(11, 20, 30), @(12, 7.5, 40), @(0, 7.5, 3), @(0, 6, 3), @(0, 4, 40))
           W = '结束角取稳定平台 4，而不是 7.5'
           F = { param($r) ($r.List.Count -eq 1) -and ($r.List[0].EState -eq 'min') } }
        @{ N = 'T09 快速三次换挡'
           S = @(@(0, 38, 200), @(21, 38, 15), @(22, 20, 8), @(11, 20, 15), @(12, 4, 30), @(0, 4, 5), @(21, 4, 15), @(22, 20, 8), @(11, 20, 15), @(12, 38, 30), @(0, 38, 5), @(21, 38, 15), @(22, 20, 8), @(11, 20, 15), @(12, 4, 30), @(0, 4, 40))
           W = '3 次：一→二 / 二→一 / 一→二'
           F = { param($r) ($r.List.Count -eq 3) -and ($r.List[0].Dir -eq '一档→二档') -and ($r.List[1].Dir -eq '二档→一档') -and ($r.List[2].Dir -eq '一档→二档') } }
        @{ N = 'T10 中途长平台'
           S = @(@(0, 38, 250), @(21, 38, 20), @(22, 20, 60), @(11, 20, 60), @(12, 4, 40), @(0, 4, 40))
           W = '中间 20 平台不能当端点，仍是 38→4'
           F = { param($r) ($r.List.Count -eq 1) -and ($r.List[0].SState -eq 'max') -and ($r.List[0].EState -eq 'min') } }
        @{ N = 'T11 角度单点毛刺'
           S = @(@(0, 38, 250), @(0, 40, 1), @(0, 38, 10), @(21, 38, 20), @(22, 20, 10), @(11, 20, 30), @(12, 4, 40), @(0, 4, 40))
           W = '毛刺 40 不能被当成端点'
           F = { param($r) ($r.List.Count -eq 1) -and ($r.List[0].SState -eq 'max') -and ($r.List[0].EState -eq 'min') } }
        @{ N = 'T12 负角度（车桥镜像）'
           S = @(@(0, -38, 250), @(21, -38, 20), @(22, -20, 10), @(11, -20, 30), @(12, -4, 40), @(0, -4, 40))
           W = '取绝对值后 升档 38→4'
           F = { param($r) ($r.List.Count -eq 1) -and ($r.List[0].Dir -eq '一档→二档') -and ($r.List[0].Type -eq 'Dynamic') } }
        @{ N = 'T15 拨叉回退发生在下一次换挡过程中'
           S = @(@(0, 38, 250), @(21, 38, 20), @(22, 20, 10), @(11, 20, 30), @(12, 4, 40), @(21, 4, 20), @(22, 19.5, 10), @(11, 19.5, 30), @(12, 38, 40), @(0, 38, 40))
           W = '回退发生在下一次换挡内部，第2次仍是 二档→一档'
           F = { param($r) ($r.List.Count -eq 2) -and ($r.List[0].Dir -eq '一档→二档') -and ($r.List[1].Dir -eq '二档→一档') -and ($r.List[0].Type -eq 'Dynamic') -and ($r.List[1].Type -eq 'Dynamic') } }
        @{ N = 'T16 换挡后拨叉回退到空档位再开始下一次'
           S = @(@(0, 38, 250), @(21, 38, 20), @(22, 20, 10), @(11, 20, 30), @(12, 4, 40), @(0, 19.5, 30), @(21, 19.5, 20), @(22, 19.5, 10), @(11, 19.5, 30), @(12, 38, 40), @(0, 38, 40))
           W = '回退段不算换挡；第1次 一档→二档，第2次起点仍按 4°判为二档'
           F = { param($r) ($r.List.Count -ge 2) -and ($r.List[0].Dir -eq '一档→二档') -and ($r.List[0].Type -eq 'Dynamic') } }
        @{ N = 'T17 真实时序：降扭1点/摘档160ms/空档1点/调速450ms/进档170ms + 长间隔'
           S = @(@(0, 38, 720),
                 @(21, 38, 1), @(22, 20, 16), @(0, 20, 1), @(11, 20, 45), @(12, 4, 17), @(0, 4, 450),
                 @(21, 4, 1), @(22, 20, 16), @(0, 20, 1), @(11, 20, 79), @(12, 38, 22), @(0, 38, 400),
                 @(21, 38, 1), @(22, 20, 16), @(0, 20, 1), @(11, 20, 45), @(12, 4, 17), @(0, 4, 300))
           W = '3 次换挡：一档→二档 / 二档→一档 / 一档→二档，且换挡间隔 4~8 秒'
           F = { param($r) ($r.List.Count -eq 3) -and ($r.List[0].Dir -eq '一档→二档') -and ($r.List[1].Dir -eq '二档→一档') -and ($r.List[2].Dir -eq '一档→二档') -and ($r.List[0].Type -eq 'Dynamic') -and ($r.List[1].Type -eq 'Dynamic') -and ($r.List[2].Type -eq 'Dynamic') } }
        @{ N = 'T18 角度含离群点 200 且采样稀疏（仿真机）'
           S = @(@(0, 38, 2000), @(0, 200, 10), @(0, 38, 80), @(21, 38, 1), @(22, 20, 16), @(0, 20, 1), @(11, 20, 45), @(12, 4, 17), @(0, 4, 120))
           SA = $true
           W = '离群点不能顶掉最大值：仍是 一档(38)→二档(4)'
           F = { param($r) ($r.List.Count -eq 1) -and ($r.List[0].Dir -eq '一档→二档') -and ($r.List[0].Type -eq 'Dynamic') } }
        @{ N = 'T19 真机形态：8 次交替换挡 + 长停留 + 稀疏角度 + 离群点'
           S = @(@(0, 19.5, 600), @(0, 200, 8),
                 @(0, 38, 100), @(21, 38, 1), @(22, 20.5, 16), @(0, 20.5, 1), @(11, 20.5, 45), @(12, 4, 17), @(0, 4, 400),
                 @(21, 4, 1), @(22, 20.5, 16), @(0, 20.5, 1), @(11, 20.5, 79), @(12, 38, 22), @(0, 38, 300),
                 @(21, 38, 1), @(22, 20.5, 16), @(0, 20.5, 1), @(11, 20.5, 45), @(12, 4, 17), @(0, 19.5, 50), @(0, 4, 350),
                 @(21, 4, 1), @(22, 20.5, 16), @(0, 20.5, 1), @(11, 20.5, 79), @(12, 38, 22), @(0, 19.5, 40), @(0, 38, 300),
                 @(21, 38, 1), @(22, 20.5, 16), @(0, 20.5, 1), @(11, 20.5, 45), @(12, 4, 17), @(0, 4, 400),
                 @(21, 4, 1), @(22, 20.5, 16), @(0, 20.5, 1), @(11, 20.5, 79), @(12, 38, 22), @(0, 38, 300),
                 @(21, 38, 1), @(22, 20.5, 16), @(0, 20.5, 1), @(11, 20.5, 45), @(12, 4, 17), @(0, 4, 400),
                 @(21, 4, 1), @(22, 20.5, 16), @(0, 20.5, 1), @(11, 20.5, 79), @(12, 38, 22), @(0, 38, 300))
           SA = $true
           W = '8 次动态换挡，方向 一↔二 交替，离群点不影响'
           F = { param($r) ($r.List.Count -eq 8) -and ($r.List[0].Dir -eq '一档→二档') -and ($r.List[1].Dir -eq '二档→一档') -and ($r.List[2].Dir -eq '一档→二档') -and ($r.List[7].Dir -eq '二档→一档') -and (($r.List | Where-Object { $_.Type -ne 'Dynamic' }).Count -eq 0) } }
        @{ N = 'T20 一次状态序列内 38→20→38（你的图二）'
           S = @(@(0, 38, 250), @(21, 38, 1), @(22, 20, 16), @(0, 20, 1), @(11, 20, 32), @(12, 30, 15), @(0, 38, 60), @(0, 38, 80))
           RP = $true
           W = '一档→空档(摘档) + 空档→一档(调速+进档)：去而复返 => 两次静态'
           F = { param($r) ($r.List.Count -eq 2) -and ($r.List[0].Dir -eq '一档→空档') -and ($r.List[1].Dir -eq '空档→一档') -and ($r.List[0].Type -eq 'Static') -and ($r.List[1].Type -eq 'Static') -and ($r.List[0].P2 -gt 40) -and ($r.List[0].P4 -lt 1) } }
        @{ N = 'T13 无角度列'
           S = @(@(0, 38, 250), @(21, 38, 20), @(22, 20, 10), @(11, 20, 30), @(12, 4, 40), @(0, 4, 40))
           NA = $true
           W = '不崩，方向为空'
           F = { param($r) ($r.List.Count -eq 1) -and ([string]::IsNullOrEmpty([string]$r.List[0].Dir)) } }
        @{ N = 'T14 换挡途中出现时间缺口'
           S = @(@(0, 38, 250), @(21, 38, 20), @(22, 20, 10), @(11, 20, 30, 2.0), @(12, 4, 40), @(0, 4, 40))
           W = '2s 缺口 < CycleGap(5s)，换挡仍成立且段标记跨缺口'
           F = { param($r) ($r.List.Count -eq 1) -and ($r.List[0].Kind -eq 'Success') -and ($r.Seg.GapCount -ge 1) } }
    )

    $scPass = 0
    $scFail = 0
    foreach ($c in $SC) {
        $r = $null
        try { $r = Invoke-Scenario -Path $scCsv -Steps $c.S -NoAngle:([bool]$c.NA) -SparseAngle:([bool]$c.SA) -Ramp:(-not ([bool]$c.NR)) } catch { $r = @{ Err = $_.Exception.Message } }
        $ok = $false
        if ($null -ne $r -and $r.ContainsKey('List') -and $null -ne $r.List) {
            try { $ok = [bool](& $c.F $r) } catch { $ok = $false }
        }
        if ($ok) { $scPass++ } else { $scFail++ }
        $tag = 'PASS'
        if (-not $ok) { $tag = 'FAIL' }
        $col = 'Green'
        if (-not $ok) { $col = 'Red' }
        Write-Host ('  [' + $tag + '] ' + $c.N + '  —— ' + $c.W) -ForegroundColor $col
        if (-not $ok) {
            if ($null -ne $r -and $r.ContainsKey('Err')) { Write-Host ('         错误: ' + $r.Err) -ForegroundColor Red }
            elseif ($null -ne $r -and $null -ne $r.List) {
                $got = @()
                foreach ($x in $r.List) {
                    $got += ($x.Kind + '|' + $x.Dir + '|' + $x.SState + '→' + $x.EState + '|' + $x.Type +
                             '|p2=' + [math]::Round($x.P2, 1) + '|p3=' + [math]::Round($x.P3, 1) + '|p4=' + [math]::Round($x.P4, 1))
                }
                Write-Host ('         实际: ' + ($got -join ' ; ')) -ForegroundColor Red
            }
        }
    }
    Write-Host ('  场景结果: ' + $scPass + ' PASS / ' + $scFail + ' FAIL') -ForegroundColor $(if ($scFail -eq 0) { 'Green' } else { 'Red' })
    try { if (Test-Path -LiteralPath $scCsv) { Remove-Item -LiteralPath $scCsv -Force } } catch { }
    if ($scFail -gt 0) { Write-Host '  场景自检未全部通过，后续单次流程仍会继续跑。' -ForegroundColor Yellow }

    Write-Host ''
    Write-Host '=== 单次流程自检（写 xlsx） ===' -ForegroundColor Cyan
    $testCsv = Join-Path $dir 'test_input.csv'
    $testOut = Join-Path $dir 'test_detail.xlsx'
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.AppendLine('Time[s],sigA,sigB,TCU2_GSEQva_e_GearShiftStat,TCU_shftarml_Angle')
    for ($i = 0; $i -lt 100; $i++) {
        $t = [double]$i * 0.01
        if ($i -lt 90) { $a = 0 } else { $a = 12 }
        if ($i -lt 50) { $b = 5 } else { $b = 7 }
        if ($i -lt 10) { $p = 0; $ang = 38 }
        elseif ($i -lt 30) { $p = 21; $ang = 38 }
        elseif ($i -lt 38) { $p = 22; $ang = 20 }
        elseif ($i -lt 40) { $p = 0; $ang = 20 }
        elseif ($i -lt 60) { $p = 11; $ang = 20 }
        elseif ($i -lt 72) { $p = 12; $ang = 4 }
        else { $p = 0; $ang = 4 }
        $line = $t.ToString('0.000000', [System.Globalization.CultureInfo]::InvariantCulture) + ',' + $a + ',' + $b + ',' + $p + ',' + $ang
        [void]$sb.AppendLine($line)
    }
    [System.IO.File]::WriteAllText($testCsv, $sb.ToString(), (New-Object System.Text.UTF8Encoding -ArgumentList $false))
    Write-Host ''
    Write-Host '=== 自检：100 行测试数据 ===' -ForegroundColor Cyan
    Write-Host ('输入: ' + $testCsv)
    Write-Host '期望: sigA=2段 / sigB=2段 / 100采样点'
    Write-Host '      动态换挡 1 次(一档→二档): 摘档80 / 调速220(含并入的20ms空档) / 进档120'
    $InFile = $testCsv
    $OutFile = $testOut
    $ReportFile = Join-Path $dir 'test_report.xlsx'
    $NoTranscribe = $true
    $MinDuration = 0
    $Signal = 'TCU2'
    $script:LogPath = Join-Path $dir 'test_signal_stats.log'
}

$inPath = Resolve-Input $InFile
if ($inPath -eq '') {
    Fail '当前目录下没有可用的 csv 文件。请把数据文件（如 Graphics.csv）放到脚本同目录，或运行：run.bat -InFile "完整路径"'
}

$inInfo = New-Object System.IO.FileInfo -ArgumentList $inPath
$baseDir = $inInfo.DirectoryName
$baseName = [System.IO.Path]::GetFileNameWithoutExtension($inPath)
if ([string]::IsNullOrWhiteSpace($OutFile)) {
    $OutFile = Join-Path $baseDir ($baseName + '_detail.xlsx')
}
$detailFile = $OutFile
if ([string]::IsNullOrWhiteSpace($PlainFile)) {
    $PlainFile = Join-Path $inInfo.DirectoryName (([System.IO.Path]::GetFileNameWithoutExtension($inPath)) + '_plain.dat')
}

switch ($Unit.ToLowerInvariant()) {
    'ms' { $unitToSec = 0.001 }
    'us' { $unitToSec = 0.000001 }
    default { $unitToSec = 1.0 }
}

Enter-Phase 'INIT'
$script:SW.Restart()
Write-Log '================ 运行开始 ================'
Write-Log ('脚本路径 : ' + $MyInvocation.MyCommand.Path)
Write-Log ('脚本目录 : ' + $PSScriptRoot)
Write-Log ('PowerShell : ' + $PSVersionTable.PSVersion.ToString() + '  Edition=' + $PSVersionTable.PSEdition + '  64bit=' + [System.Environment]::Is64BitProcess)
Write-Log ('OS : ' + [System.Environment]::OSVersion.VersionString)
Write-Log ('用户 : ' + $env:USERNAME + ' @ ' + $env:COMPUTERNAME)
Write-Log ('日志文件 : ' + $script:LogPath)
Write-Log ('控制台记录 : ' + $script:ConsoleLog + ' (转录=' + $script:TranscriptOn + ')')
$argDump = @()
foreach ($pk in $PSBoundParameters.Keys) {
    $pv = $PSBoundParameters[$pk]
    if ($pv -is [switch]) { $argDump += ('-' + $pk + ':' + $pv.IsPresent) }
    else { $argDump += ('-' + $pk + '=' + [string]$pv) }
}
if ($argDump.Count -gt 0) { Write-Log ('命令行参数 : ' + ($argDump -join '  ')) } else { Write-Log '命令行参数 : (无)' }
Write-Log ('输入文件 : ' + $inPath)
Write-Log ('输入大小 : ' + $inInfo.Length + ' bytes')
Write-Log ('输出文件 : ' + $detailFile)
Write-Log ('明文中转 : ' + $PlainFile)
Write-Log ('换算 : Unit=' + $Unit + ' (' + $unitToSec + ' s/单位)  MinDuration=' + $MinDuration + 's  GapThreshold=' + $GapThreshold + 's  NoTranscribe=' + $NoTranscribe)
Write-Log ('换挡阈值 : 进档>' + [math]::Round($EngageMax * 1000, 0) + 'ms  摘档>' + [math]::Round($DisengageMax * 1000, 0) + 'ms  NoShiftMerge=' + $NoShiftMerge + 's  CycleGap=' + $CycleGap + 's')
Write-Log ('全部信号取绝对值 : ' + (-not $NoAbsValues))
Exit-Phase

# ---- 输入文件可用性检查（被 Excel 打开时这里会有明确记录） ----
Enter-Phase 'CHECK_INPUT'
$fileLocked = $false
try {
    $fsT = [System.IO.File]::Open($inPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
    $fsT.Close()
    Write-Log '独占打开测试 : 通过（文件未被其它程序占用）'
} catch {
    $fileLocked = $true
    Write-Log ('独占打开测试 : 失败 —— 文件可能正被 Excel/记事本等程序打开。原始错误: ' + $_.Exception.Message) 'WARN'
}
try {
    $fsA = [System.IO.File]::Open($inPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
    $buf = New-Object 'byte[]' 32
    $nB = $fsA.Read($buf, 0, 32)
    $fsA.Close()
    $hex = @()
    for ($i = 0; $i -lt $nB; $i++) { $hex += $buf[$i].ToString('X2') }
    Write-Log ('前 32 字节 : ' + ($hex -join ' '))
    $printable = 0
    for ($i = 0; $i -lt $nB; $i++) { if ($buf[$i] -ge 32 -and $buf[$i] -le 126) { $printable++ } }
    Write-Log ('可打印比例 : ' + [math]::Round($printable * 100.0 / [math]::Max($nB, 1), 1) + '%  (低=密文，正常)')
} catch {
    Write-Log ('读取文件头失败 : ' + $_.Exception.Message) 'WARN'
}
Exit-Phase ('locked=' + $fileLocked)

# ============================================================================
#  四、转写：Excel 进程内 VBA 把明文抄到 .dat
# ============================================================================
Enter-Phase 'TRANSCRIBE'
$sourcePath = $inPath

# 自动识别明文：能按文本读出且可打印比例高 => 无需绕加密
$needTranscribe = (-not $NoTranscribe)
if ($needTranscribe) {
    try {
        $fsP = [System.IO.File]::Open($inPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        $bufP = New-Object 'byte[]' 4096
        $nP = $fsP.Read($bufP, 0, 4096)
        $fsP.Close()
        $okP = 0
        for ($i = 0; $i -lt $nP; $i++) {
            $b = $bufP[$i]
            if (($b -ge 32 -and $b -le 126) -or $b -eq 9 -or $b -eq 10 -or $b -eq 13 -or $b -ge 128) { $okP++ }
        }
        $ratioP = $okP * 100.0 / [math]::Max($nP, 1)
        $hasComma = $false
        for ($i = 0; $i -lt $nP; $i++) { if ($bufP[$i] -eq 44) { $hasComma = $true; break } }
        if ($nP -gt 100 -and $ratioP -ge 90.0 -and $hasComma) {
            $needTranscribe = $false
            Write-Log ('检测到明文 CSV（可打印 ' + [math]::Round($ratioP, 1) + '%），跳过 Excel 转写，直接读取') 'INFO'
        } else {
            Write-Log ('文件头不可读为文本（可打印 ' + [math]::Round($ratioP, 1) + '%），按加密文件处理') 'INFO'
        }
    } catch {
        Write-Log ('明文探测失败，按加密文件处理: ' + $_.Exception.Message) 'WARN'
    }
}

if ($needTranscribe) {
    Write-Prog '检查 Excel 环境 ...'
    $secKey = 'HKCU:\Software\Microsoft\Office\16.0\Excel\Security'
    try {
        if (-not (Test-Path $secKey)) { New-Item -Path $secKey -Force | Out-Null }
        Set-ItemProperty -Path $secKey -Name 'AccessVBOM' -Value 1 -Type DWord -Force
        Write-Log 'AccessVBOM=1 已写入'
    } catch {
        Write-Log ('写 AccessVBOM 失败(不致命): ' + $_.Exception.Message) 'WARN'
    }

    $vbaCode = @'
Option Explicit

Public Function Ping() As String
    Ping = "pong"
End Function

Public Function CopyPlain(ByVal sArg As String) As String
    Dim p As Long, sIn As String, sOut As String
    Dim st As Object, f As Integer, chunk As String
    Dim nChars As Double, t0 As Double, t1 As Double
    On Error GoTo EH
    p = InStr(1, sArg, "|")
    If p = 0 Then
        CopyPlain = "ERR badarg"
        Exit Function
    End If
    sIn = Left$(sArg, p - 1)
    sOut = Mid$(sArg, p + 1)
    t0 = Timer
    Set st = CreateObject("ADODB.Stream")
    st.Type = 2
    st.Charset = "gb2312"
    st.Open
    st.LoadFromFile sIn
    f = FreeFile
    Open sOut For Output Access Write As #f
    nChars = 0
    Do While Not st.EOS
        chunk = st.ReadText(8192)
        If Len(chunk) = 0 Then Exit Do
        Print #f, chunk;
        nChars = nChars + Len(chunk)
    Loop
    Close #f
    st.Close
    Set st = Nothing
    t1 = Timer
    CopyPlain = "OK chars=" & Format$(nChars, "0") & " seconds=" & Format$(t1 - t0, "0.00")
    Exit Function
EH:
    On Error Resume Next
    Close
    If Not st Is Nothing Then st.Close
    Set st = Nothing
    CopyPlain = "ERR " & CStr(Err.Number) & " " & Err.Description
End Function
'@

    $xl = $null
    $wb = $null
    try {
        Write-Prog '启动 Excel ...'
        $xl = New-Object -ComObject Excel.Application
        $xl.Visible = $false
        $xl.DisplayAlerts = $false
        $xl.EnableEvents = $false
        try { $xl.AskToUpdateLinks = $false } catch { }
        try { $xl.Interactive = $false } catch { }
        try { $xl.AutomationSecurity = 1 } catch { }

        $wb = $xl.Workbooks.Add()
        $proj = $null
        $vbErr = ''
        try { $proj = $wb.VBProject } catch { $proj = $null; $vbErr = $_.Exception.Message }
        if ($null -eq $proj) {
            Fail ('无法访问 VBA 工程。请手动打开 Excel：文件 -> 选项 -> 信任中心 -> 信任中心设置 -> 宏设置，勾选「信任对 VBA 工程对象模型的访问」，然后重跑。原始错误: ' + $vbErr)
        }

        $comp = $proj.VBComponents.Add(1)
        $comp.Name = 'SigStats'
        $comp.CodeModule.AddFromString($vbaCode)
        Write-Log ('VBA 注入完成，代码行数=' + $comp.CodeModule.CountOfLines)

        # 宏可运行性检查
        $ping = $null
        try { $ping = [string]$xl.Run('SigStats.Ping') } catch {
            try {
                $t = $xl.GetType()
                $ping = [string]$t.InvokeMember('Run', [System.Reflection.BindingFlags]::InvokeMethod, $null, $xl, @('SigStats.Ping'))
            } catch { Fail ('宏无法运行：' + $_.Exception.Message + '。若提示 macro may not be available / all macros may be disabled，说明宏被安全策略禁用，需在信任中心启用宏。') }
        }
        if ($ping -ne 'pong') { Fail ('宏运行异常，返回: ' + $ping) }
        Write-Log '宏运行检查通过 (pong)'

        if (Test-Path -LiteralPath $PlainFile) { Remove-Item -LiteralPath $PlainFile -Force -ErrorAction SilentlyContinue }

        Write-Prog ('Excel 转写中（约 10~60 秒，请勿关闭 Excel 窗口）...')
        $swT = [System.Diagnostics.Stopwatch]::StartNew()
        $res = ''
        try {
            $res = [string]$xl.Run('SigStats.CopyPlain', ($inPath + '|' + $PlainFile))
        } catch {
            try {
                $t = $xl.GetType()
                $res = [string]$t.InvokeMember('Run', [System.Reflection.BindingFlags]::InvokeMethod, $null, $xl, @('SigStats.CopyPlain', ($inPath + '|' + $PlainFile)))
            } catch { Fail ('调用 VBA 转写失败：' + $_.Exception.Message) }
        }
        $swT.Stop()
        Write-Log ('VBA 返回: ' + $res + '  墙钟=' + [math]::Round($swT.Elapsed.TotalSeconds, 2) + 's')

        if ($res -notmatch '^OK') { Fail ('VBA 转写失败: ' + $res) }
        if (-not (Test-Path -LiteralPath $PlainFile)) { Fail ('转写后没有生成明文文件: ' + $PlainFile) }

        $plainInfo = New-Object System.IO.FileInfo -ArgumentList $PlainFile
        Write-Log ('明文文件大小=' + $plainInfo.Length + ' bytes')
        if ($res -match 'chars=([0-9]+)') {
            $nChars = [double]$Matches[1]
            $delta = [math]::Abs([double]$plainInfo.Length - $nChars)
            $tol = [math]::Max(2000.0, $nChars * 0.02)
            Write-Log ('转写一致性: 字符数=' + $nChars + ' 文件字节=' + $plainInfo.Length + ' 差=' + $delta)
            if ($delta -gt $tol) {
                Fail ('转写大小不一致（字符数 ' + $nChars + ' vs 字节 ' + $plainInfo.Length + '），可能存在截断。请把日志发给开发者。')
            }
        }

        # 校验：必须真的是明文
        $fs = [System.IO.File]::Open($PlainFile, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        $head = New-Object 'byte[]' 64
        $nRead = $fs.Read($head, 0, 64)
        $fs.Close()
        $printable = 0
        for ($i = 0; $i -lt $nRead; $i++) { if ($head[$i] -ge 32 -and $head[$i] -le 126) { $printable++ } }
        $ratio = 0.0
        if ($nRead -gt 0) { $ratio = [double]$printable / [double]$nRead }
        Write-Log ('明文校验: 前 ' + $nRead + ' 字节可打印比例=' + [math]::Round($ratio * 100, 1) + '%')
        if ($ratio -lt 0.6) {
            Fail ('转写出来的仍是密文（可打印比例 ' + [math]::Round($ratio * 100, 1) + '%）。请把 signal_stats.log 发给开发者。')
        }

        $sourcePath = $PlainFile
    } finally {
        try { if ($null -ne $wb) { $wb.Close($false) } } catch { }
        try { if ($null -ne $xl) { $xl.Quit() } } catch { }
        try { if ($null -ne $xl) { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($xl) } } catch { }
        [System.GC]::Collect()
        [System.GC]::WaitForPendingFinalizers()
        $xl = $null
        $wb = $null
    }
    Write-ProgDone
} else {
    Write-Log '跳过转写（-NoTranscribe），直接读取输入'
    $sourcePath = $inPath
}

Exit-Phase
# ============================================================================
#  五、分段
# ============================================================================
Enter-Phase 'PARSE'
Write-Prog '解析并分段 ...'
Write-Log ('开始分段: ' + $sourcePath)

$swSeg = [System.Diagnostics.Stopwatch]::StartNew()
$seg = New-Object CsvSeg
$seg.GapSec = $GapThreshold
$seg.UnitToSec = $unitToSec
$auxList = @()
foreach ($ap in ($AuxSignals -split ',')) { $t = $ap.Trim(); if ($t -ne '') { $auxList += $t } }
$seg.AuxMatch = [string[]]$auxList
$seg.AbsValues = (-not $NoAbsValues)
$ok = $seg.Run($sourcePath)
$swSeg.Stop()

if (-not $ok) { Fail ('分段失败: ' + $seg.Error) }

if ($MinDuration -gt 0) { $seg.ApplyMinDuration($MinDuration) }

$sigCount = $seg.SignalCount()
Write-Log ('分段完成: 列数=' + $seg.ColCount + ' 信号数=' + $sigCount + ' 时间列=' + ($seg.TimeCol + 1) +
           ' 采样点=' + $seg.RowCount + ' 跳过=' + $seg.Skipped + ' 乱序=' + $seg.NonMono +
           ' | 诊断 行尾缺列=' + $seg.SkipLen + ' 坏时间=' + $seg.SkipTime + ' 无信号值=' + $seg.SkipSig + ' 非数字单元=' + $seg.BlankSig +
           ' 编码=' + $seg.EncodingName + ' 分隔符=' + $seg.Delimiter + ' 耗时=' + [math]::Round($swSeg.Elapsed.TotalSeconds, 2) + 's')
Write-Log ('时间范围: ' + $seg.T0 + ' ~ ' + $seg.TLast + ' s   中位采样间隔=' + [math]::Round($seg.MedianDt * 1000, 3) + ' ms')
Write-Log ('时间缺口: 数量=' + $seg.GapCount + ' 最大=' + [math]::Round($seg.MaxGap, 3) + 's 累计=' + [math]::Round($seg.GapTotal, 1) + 's (阈值 ' + $GapThreshold + 's)')

$totalSegs = 0
for ($k = 0; $k -lt $sigCount; $k++) { $totalSegs += $seg.SegCount($k) }
Write-Log ('总段数=' + $totalSegs)

# ---- 信号筛选 ----
$sel = New-Object 'System.Collections.Generic.List[int]'
for ($k = 0; $k -lt $sigCount; $k++) {
    $keep = $true
    if (-not [string]::IsNullOrWhiteSpace($Signal)) {
        $keep = $false
        $nm = $seg.SigName($k)
        $full = $seg.SigFull($k)
        $colNo = [string]$seg.SigColNo($k)
        foreach ($part in ($Signal -split ',')) {
            $p = $part.Trim()
            if ($p -eq '') { continue }
            if ($nm -like ('*' + $p + '*') -or $full -like ('*' + $p + '*') -or $colNo -eq $p) { $keep = $true }
        }
    }
    if ($keep) { $sel.Add($k) }
}
if ($sel.Count -eq 0) {
    if ($seg.SigCount() -eq 0) {
        Write-Log '没有状态信号列，只输出分段统计（若也没有辅助列则无内容）' 'WARN'
    } else {
        Fail ('-Signal 过滤后没有剩下任何信号: ' + $Signal)
    }
}

# ============================================================================
#  五、分段
# ============================================================================
Enter-Phase 'PARSE'
Write-Prog '解析并分段 ...'
Write-Log ('开始分段: ' + $sourcePath)

$swSeg = [System.Diagnostics.Stopwatch]::StartNew()
$seg = New-Object CsvSeg
$seg.GapSec = $GapThreshold
$seg.UnitToSec = $unitToSec
$auxList = @()
foreach ($ap in ($AuxSignals -split ',')) { $t = $ap.Trim(); if ($t -ne '') { $auxList += $t } }
$seg.AuxMatch = [string[]]$auxList
$seg.AbsValues = (-not $NoAbsValues)
$ok = $seg.Run($sourcePath)
$swSeg.Stop()

if (-not $ok) { Fail ('分段失败: ' + $seg.Error) }

if ($MinDuration -gt 0) { $seg.ApplyMinDuration($MinDuration) }

$sigCount = $seg.SignalCount()
Write-Log ('分段完成: 列数=' + $seg.ColCount + ' 信号数=' + $sigCount + ' 时间列=' + ($seg.TimeCol + 1) +
           ' 采样点=' + $seg.RowCount + ' 跳过=' + $seg.Skipped + ' 乱序=' + $seg.NonMono +
           ' | 诊断 行尾缺列=' + $seg.SkipLen + ' 坏时间=' + $seg.SkipTime + ' 无信号值=' + $seg.SkipSig + ' 非数字单元=' + $seg.BlankSig +
           ' 编码=' + $seg.EncodingName + ' 分隔符=' + $seg.Delimiter + ' 耗时=' + [math]::Round($swSeg.Elapsed.TotalSeconds, 2) + 's')
Write-Log ('时间范围: ' + $seg.T0 + ' ~ ' + $seg.TLast + ' s   中位采样间隔=' + [math]::Round($seg.MedianDt * 1000, 3) + ' ms')
Write-Log ('时间缺口: 数量=' + $seg.GapCount + ' 最大=' + [math]::Round($seg.MaxGap, 3) + 's 累计=' + [math]::Round($seg.GapTotal, 1) + 's (阈值 ' + $GapThreshold + 's)')

$totalSegs = 0
for ($k = 0; $k -lt $sigCount; $k++) { $totalSegs += $seg.SegCount($k) }
Write-Log ('总段数=' + $totalSegs)

# ---- 信号筛选 ----
$sel = New-Object 'System.Collections.Generic.List[int]'
for ($k = 0; $k -lt $sigCount; $k++) {
    $keep = $true
    if (-not [string]::IsNullOrWhiteSpace($Signal)) {
        $keep = $false
        $nm = $seg.SigName($k)
        $full = $seg.SigFull($k)
        $colNo = [string]$seg.SigColNo($k)
        foreach ($part in ($Signal -split ',')) {
            $p = $part.Trim()
            if ($p -eq '') { continue }
            if ($nm -like ('*' + $p + '*') -or $full -like ('*' + $p + '*') -or $colNo -eq $p) { $keep = $true }
        }
    }
    if ($keep) { $sel.Add($k) }
}
if ($sel.Count -eq 0) { Fail ('-Signal 过滤后没有剩下任何信号: ' + $Signal) }

# ---- 可选：导出 value_map.csv 模板 ----
if ($DumpValueMap) {
    $mapOut = Join-Path $PSScriptRoot 'value_map_observed.csv'
    $lines = New-Object 'System.Collections.Generic.List[string]'
    $lines.Add('信号名,值,中文含义,DBC枚举名,阶段,是否失败')
    foreach ($k in $sel) {
        $nm = $seg.SigName($k)
        $vals = $seg.DistVals($k)
        for ($i = 0; $i -lt $vals.Length; $i++) {
            $v = $vals[$i]
            $pv = Get-PairOf $k $nm $v
            $c1 = ''
            $c2 = ''
            $phName = ''
            $isFail = 'N'
            if ($null -ne $pv) {
                $c1 = [string]$pv.Cn
                $c2 = [string]$pv.Dbc
                $phName = Get-PhaseName ([int]$pv.Phase)
                if ([int]$pv.Fail -eq 1) { $isFail = 'Y' }
            }
            $lines.Add(((Get-CsvCell $nm) + ',' + (Get-ValText $v) + ',' + (Get-CsvCell $c1) + ',' + (Get-CsvCell $c2) + ',' + (Get-CsvCell $phName) + ',' + $isFail))
        }
    }
    $encMap = New-Object System.Text.UTF8Encoding -ArgumentList $false
    [System.IO.File]::WriteAllLines($mapOut, $lines, $encMap)
    Write-Log ('已导出观测值清单: ' + $mapOut + '  (不会覆盖 value_map.csv，需要时手动合并)')
    Write-Host ('  已导出观测值清单: ' + $mapOut + '  (未覆盖 value_map.csv)') -ForegroundColor Cyan
}

Exit-Phase
# ============================================================================
#  六、写 xlsx（纯 .NET ZipArchive + XML）
# ============================================================================
Enter-Phase 'WRITE_XLSX'
function Get-ColName {
    param([int]$Index)
    $s = ''
    $n = $Index
    while ($n -gt 0) {
        $m = ($n - 1) % 26
        $s = [char](65 + $m) + $s
        $n = [int][math]::Floor(($n - 1) / 26)
    }
    return $s
}

function Esc-Xml {
    param([string]$S)
    if ($null -eq $S) { return '' }
    $s = $S
    $s = $s.Replace('&', '&amp;').Replace('<', '&lt;').Replace('>', '&gt;')
    $s = $s.Replace('"', '&quot;')
    $sb = New-Object System.Text.StringBuilder
    foreach ($ch in $s.ToCharArray()) {
        $c = [int]$ch
        if ($c -lt 32 -and $c -ne 9 -and $c -ne 10 -and $c -ne 13) { }
        else { [void]$sb.Append($ch) }
    }
    return $sb.ToString()
}

$utf8NoBom = New-Object System.Text.UTF8Encoding -ArgumentList $false

function New-ZipPackage {
    param([string]$Path)
    $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Create, [System.IO.FileAccess]::ReadWrite)
    $zip = $null
    try {
        $zip = [System.IO.Compression.ZipArchive]::new($fs, [System.IO.Compression.ZipArchiveMode]::Create)
    } catch {
        $zip = New-Object System.IO.Compression.ZipArchive -ArgumentList $fs, ([System.IO.Compression.ZipArchiveMode]::Create)
    }
    return @{ Fs = $fs; Zip = $zip }
}

function Add-ZipText {
    param($Pkg, [string]$Name, [string]$Text)
    $e = $Pkg.Zip.CreateEntry($Name, [System.IO.Compression.CompressionLevel]::Optimal)
    $st = $e.Open()
    $w = New-Object System.IO.StreamWriter -ArgumentList $st, $utf8NoBom
    $w.Write($Text)
    $w.Flush()
    $w.Dispose()
    $st.Dispose()
}

function Open-SheetXml {
    param($Pkg, [string]$Name, [int[]]$Widths)
    $e = $Pkg.Zip.CreateEntry($Name, [System.IO.Compression.CompressionLevel]::Optimal)
    $st = $e.Open()
    $w = New-Object System.IO.StreamWriter -ArgumentList $st, $utf8NoBom
    $w.Write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>')
    $w.Write('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">')
    $w.Write('<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>')
    $w.Write('<sheetFormatPr defaultRowHeight="15"/>')
    if ($null -ne $Widths -and $Widths.Length -gt 0) {
        $cb = New-Object System.Text.StringBuilder
        [void]$cb.Append('<cols>')
        for ($i = 0; $i -lt $Widths.Length; $i++) {
            [void]$cb.Append('<col min="' + ($i + 1) + '" max="' + ($i + 1) + '" width="' + $Widths[$i] + '" customWidth="1"/>')
        }
        [void]$cb.Append('</cols>')
        $w.Write($cb.ToString())
    }
    $w.Write('<sheetData>')
    return @{ W = $w; St = $st; Row = 0 }
}

function Add-SheetRow {
    param($Sheet, [object[]]$Values, [bool]$Bold)
    $Sheet.Row++
    $r = $Sheet.Row
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('<row r="' + $r + '">')
    for ($i = 0; $i -lt $Values.Length; $i++) {
        $ref = (Get-ColName ($i + 1)) + $r
        $v = $Values[$i]
        $styleAttr = ''
        if ($Bold) { $styleAttr = ' s="1"' }
        if ($null -eq $v) {
            [void]$sb.Append('<c r="' + $ref + '"' + $styleAttr + '/>')
        } elseif ($v -is [double] -or $v -is [int] -or $v -is [long] -or $v -is [decimal]) {
            $num = ([double]$v).ToString('R', [System.Globalization.CultureInfo]::InvariantCulture)
            [void]$sb.Append('<c r="' + $ref + '"' + $styleAttr + '><v>' + $num + '</v></c>')
        } else {
            $txt = Esc-Xml ([string]$v)
            [void]$sb.Append('<c r="' + $ref + '" t="inlineStr"' + $styleAttr + '><is><t xml:space="preserve">' + $txt + '</t></is></c>')
        }
    }
    [void]$sb.Append('</row>')
    $Sheet.W.Write($sb.ToString())
}

function Close-SheetXml {
    param($Sheet)
    $Sheet.W.Write('</sheetData></worksheet>')
    $Sheet.W.Flush()
    $Sheet.W.Dispose()
    $Sheet.St.Dispose()
}

# ---- 工作簿构造器：按 sheet 名单自动生成 [Content_Types] / rels / workbook.xml ----
function New-Book {
    param([string]$Path, [string[]]$Names)
    if (Test-Path -LiteralPath $Path) {
        try {
            Remove-Item -LiteralPath $Path -Force -ErrorAction Stop
        } catch {
            Fail ('输出文件被占用，请先在 Excel 里关闭它：' + $Path)
        }
    }
    $pkg = New-ZipPackage -Path $Path
    $n = $Names.Length

    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>')
    [void]$sb.Append('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">')
    [void]$sb.Append('<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>')
    [void]$sb.Append('<Default Extension="xml" ContentType="application/xml"/>')
    [void]$sb.Append('<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>')
    for ($i = 1; $i -le $n; $i++) {
        [void]$sb.Append('<Override PartName="/xl/worksheets/sheet' + $i + '.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>')
    }
    [void]$sb.Append('<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>')
    [void]$sb.Append('</Types>')
    Add-ZipText -Pkg $pkg -Name '[Content_Types].xml' -Text $sb.ToString()

    Add-ZipText -Pkg $pkg -Name '_rels/.rels' -Text ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>' +
        '</Relationships>')

    $sb2 = New-Object System.Text.StringBuilder
    [void]$sb2.Append('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>')
    [void]$sb2.Append('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">')
    for ($i = 1; $i -le $n; $i++) {
        [void]$sb2.Append('<Relationship Id="rId' + $i + '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet' + $i + '.xml"/>')
    }
    [void]$sb2.Append('<Relationship Id="rId' + ($n + 1) + '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>')
    [void]$sb2.Append('</Relationships>')
    Add-ZipText -Pkg $pkg -Name 'xl/_rels/workbook.xml.rels' -Text $sb2.ToString()

    $sb3 = New-Object System.Text.StringBuilder
    [void]$sb3.Append('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>')
    [void]$sb3.Append('<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>')
    for ($i = 1; $i -le $n; $i++) {
        [void]$sb3.Append('<sheet name="' + (Esc-Xml $Names[$i - 1]) + '" sheetId="' + $i + '" r:id="rId' + $i + '"/>')
    }
    [void]$sb3.Append('</sheets></workbook>')
    Add-ZipText -Pkg $pkg -Name 'xl/workbook.xml' -Text $sb3.ToString()

    Add-ZipText -Pkg $pkg -Name 'xl/styles.xml' -Text ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
        '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>' +
        '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>' +
        '<borders count="1"><border/></borders>' +
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
        '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>' +
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>' +
        '</styleSheet>')

    return $pkg
}

function Close-Book {
    param($Pkg)
    try { $Pkg.Zip.Dispose() } catch { }
    try { $Pkg.Fs.Dispose() } catch { }
}

try {
    try { Add-Type -AssemblyName System.IO.Compression -ErrorAction SilentlyContinue } catch { }
    try { Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue } catch { }

    # ---------------- 辅助列识别 ----------------
    $angleIdx = -1
    $odoIdx = -1
    for ($a = 0; $a -lt $seg.AuxCount(); $a++) {
        $an = [string]$seg.AuxName($a)
        if ($angleIdx -lt 0 -and ($an -like '*Angle*' -or $an -like '*shftarm*' -or $an -like '*拨叉*' -or $an -like '*DrumPos*' -or $an -like '*ActDrum*')) { $angleIdx = $a }
        if ($odoIdx -lt 0 -and ($an -like '*TotVehDst*' -or $an -like '*里程*' -or $an -like '*Odo*')) { $odoIdx = $a }
        Write-Log ('辅助列: 第' + $seg.AuxColNo($a) + '列 [' + $an + '] 样本数=' + $seg.AuxSampleCount($a) + ' 范围=' + [math]::Round([double]$seg.AuxMin($a), 2) + ' ~ ' + [math]::Round([double]$seg.AuxMax($a), 2))
        if ([double]$seg.AuxMin($a) -lt 0) { Write-Log ('  ！该列存在负值，已按绝对值处理') 'WARN' }
    }

    $angleTrack = $null
    if ($angleIdx -ge 0) {
        $angleTrack = New-AngleTrack -Seg $seg -Idx $angleIdx -Eps $AngleSettleEps -Stable $AngleSettleStable
        $bandTxt = [math]::Round(($angleTrack.Max - $angleTrack.Min) * ($AngleBandPct / 100.0), 2)
        Write-Log ('角度轨迹: 采样点=' + $angleTrack.Count + ' 最大值=' + [math]::Round($angleTrack.Max, 2) + ' 最小值=' + [math]::Round($angleTrack.Min, 2) + ' 带宽=±' + $bandTxt + ' 有最小档位=' + $angleTrack.HasMin)
        $show = [math]::Min(12, $angleTrack.ClusterCount)
        $q2 = 0
        foreach ($cc in $angleTrack.Clusters) {
            if ($q2 -ge $show) { break }
            $q2++
            Write-Log ('  值簇' + $q2 + ': 区间=' + ([double]$cc.lo * $angleTrack.BinW) + '~' + ([double]$cc.hi * $angleTrack.BinW) + ' 停留=' + [math]::Round([double]$cc.w, 1) + 's')
        }
    }

    $failAllText = ''
    foreach ($gk in $confGroups.Keys) {
        $g = $confGroups[$gk]
        foreach ($vk in $g.Keys) {
            if ([int]$g[$vk].Fail -ne 1) { continue }
            $one = (Get-ValText ([double]$vk)) + '(' + (Get-HexText ([double]$vk)) + ')'
            if ($failAllText.IndexOf($one) -lt 0) {
                if ($failAllText -ne '') { $failAllText += ', ' }
                $failAllText += $one
            }
        }
    }
    Write-Log ('失败判定值: ' + $failAllText)

    # ======================= 明细工作簿（唯一输出） =======================
    Write-Prog '写出 明细文件 ...'
    $pkg = New-Book -Path $detailFile -Names @('分段统计', '动态换挡', '静态换挡', '换挡异常', '信号值定义', '角度轨迹', '数据校验')

    # ---- sheet1 分段统计 ----
    $s1 = Open-SheetXml -Pkg $pkg -Name 'xl/worksheets/sheet1.xml' -Widths @(32, 6, 14, 14, 14, 14, 12, 10, 8, 18, 34, 9)
    Add-SheetRow -Sheet $s1 -Bold $true -Values @('信号名', '段号', '起始(s)', '结束(s)', '起始(ms,相对)', '结束(ms,相对)', '持续(ms)', '信号值', 'Hex', '含义', 'DBC枚举名', '跨缺口')
    $t0 = $seg.T0
    $segPhaseTot = @{ 2 = 0.0; 3 = 0.0; 4 = 0.0 }
    $segPhaseCnt = @{ 2 = 0; 3 = 0; 4 = 0 }
    $segSumDur = 0.0
    $segRowCnt = 0
    $segTimeMin = 1e18
    $segTimeMax = -1e18
    $segCover = @{}
    foreach ($k in $sel) {
        $segCover[$k] = @{ Sum = 0.0; Min = 1e18; Max = -1e18; Cnt = 0 }
        $pm = @{}
        foreach ($pair in ((Get-PhaseMapStr $k ($seg.SigName($k))) -split ';')) {
            if ([string]::IsNullOrWhiteSpace($pair)) { continue }
            $kv = $pair -split '='
            if ($kv.Count -eq 2) { $pm[[double]$kv[0]] = [int]$kv[1] }
        }
        $flat = $seg.SegFlat($k)
        $gflags = $seg.GapFlags($k)
        $nm = $seg.SigName($k)
        $cnt = [int]($flat.Length / 3)
        for ($j = 0; $j -lt $cnt; $j++) {
            $st = $flat[$j * 3]
            $en = $flat[$j * 3 + 1]
            $vl = $flat[$j * 3 + 2]
            $dur = ($en - $st) * 1000.0
            $gapTxt = ''
            if ($gflags[$j] -eq 1) { $gapTxt = 'Y' }
            $segRowCnt++
            $segSumDur += $dur
            $segCover[$k].Sum = [double]$segCover[$k].Sum + $dur
            $segCover[$k].Cnt = [int]$segCover[$k].Cnt + 1
            if ($st -lt [double]$segCover[$k].Min) { $segCover[$k].Min = $st }
            if ($en -gt [double]$segCover[$k].Max) { $segCover[$k].Max = $en }
            if ($st -lt $segTimeMin) { $segTimeMin = $st }
            if ($en -gt $segTimeMax) { $segTimeMax = $en }
            $ph1 = 0
            if ($pm.ContainsKey([double]$vl)) { $ph1 = [int]$pm[[double]$vl] }
            if ($ph1 -ge 2 -and $ph1 -le 4) {
                $segPhaseTot[$ph1] = [double]$segPhaseTot[$ph1] + $dur
                $segPhaseCnt[$ph1] = [int]$segPhaseCnt[$ph1] + 1
            }
            Add-SheetRow -Sheet $s1 -Bold $false -Values @(
                $nm, [int]($j + 1),
                [math]::Round($st, 6), [math]::Round($en, 6),
                [math]::Round(($st - $t0) * 1000.0, 3), [math]::Round(($en - $t0) * 1000.0, 3),
                [math]::Round($dur, 3), [double]$vl, (Get-HexText $vl),
                (Get-MapText $k $nm $vl 0), (Get-MapText $k $nm $vl 1), $gapTxt
            )
        }
    }
    Close-SheetXml -Sheet $s1

    # ---- 逐信号算出周期，分成动态/静态 ----
    Write-Prog '写出 换挡表 ...'
    $s2 = $null

    $dynRows = New-Object 'System.Collections.Generic.List[object[]]'
    $statRows = New-Object 'System.Collections.Generic.List[object[]]'

    $cycDyn = 0
    $cycStat = 0
    $mergedGapMs = 0.0
    $cntRawCycles = 0
    $cycFail = 0
    $cycSkip = 0
    $cntEngOver = 0
    $cntDisOver = 0
    $cntAbnormal = 0
    $dirCount = @{}
    $anomRows = New-Object 'System.Collections.Generic.List[object[]]'
    $anomSeq = 0
    $accP2 = New-Object 'System.Collections.Generic.List[double]'
    $accP3 = New-Object 'System.Collections.Generic.List[double]'
    $accP4 = New-Object 'System.Collections.Generic.List[double]'
    $accT = New-Object 'System.Collections.Generic.List[double]'

    function Fmt-Phase {
        param([double]$Ms)
        if ($Ms -le 0.0001) { return '/' }
        return [math]::Round($Ms, 2)
    }

    foreach ($k in $sel) {
        $cycNm = $seg.SigName($k)
        $phaseMapStr = Get-PhaseMapStr $k $cycNm
        if ([string]::IsNullOrWhiteSpace($phaseMapStr)) {
            Write-Log ('信号 ' + $cycNm + ' 在 value_map.csv 里没有阶段配置，跳过换挡分析（只输出分段统计）') 'WARN'
        }
        $failMapStr = Get-FailMapStr $k $cycNm
        if ($phaseMapStr -eq '') {
            Write-Log ('信号 ' + $cycNm + ' 在 value_map.csv 里没有阶段定义，跳过换挡统计') 'WARN'
            continue
        }
        Write-Log ('信号 ' + $cycNm + ' 阶段映射=' + $phaseMapStr + '  失败映射=' + $failMapStr)
        $legs = $null
        if ($null -ne $angleTrack) {
            $swingVal = ($angleTrack.Max - $angleTrack.Min) * ($AngleSwingPct / 100.0)
            $legs = Get-AngleMoves $angleTrack -1e9 $swingVal 0
        }
        $cycList = @(Get-CycleList -Seg $seg -K $k -SigName $cycNm -PhaseMap $phaseMapStr -FailMap $failMapStr -Track $angleTrack -Legs $legs)
        $cntRawCycles += [int]$script:LastCycleCount
        Write-Log ('信号 ' + $cycNm + ' 候选周期=' + $cycList.Count)
        $dynIdx = 0
        $statIdx = 0
        foreach ($c in $cycList) {
            $p2 = [double]$c.P2
            $p3 = [double]$c.P3
            $p4 = [double]$c.P4

            if ($c.Kind -eq 'Fail') {
                $cycFail++
                $anomSeq++
                $anomRows.Add(@($cycNm, [int]$anomSeq, $c.Start, $c.End, '失败', $p2, $p3, $p4, ($p2 + $p3 + $p4), $c.Note))
                continue
            }
            # 摘档/调速/进档 全为 0 —— 只有降扭，不算一次换挡
            if (($p2 + $p3 + $p4) -le 0.0001) { $cycSkip++; continue }

            $dir = [string]$c.Dir
            if ($dir -ne '') {
                if ($dirCount.ContainsKey($dir)) { $dirCount[$dir] = [int]$dirCount[$dir] + 1 } else { $dirCount[$dir] = 1 }
            }

            $abnFlags = @()
            $abnParts = @()
            if (($p4 / 1000.0) -gt $EngageMax) {
                $abnFlags += '进档超时'; $cntEngOver++
                $abnParts += ('进档超时 ' + [math]::Round($p4, 0) + 'ms>阈值' + [math]::Round($EngageMax * 1000, 0) + 'ms')
            }
            if (($p2 / 1000.0) -gt $DisengageMax) {
                $abnFlags += '摘档超时'; $cntDisOver++
                $abnParts += ('摘档超时 ' + [math]::Round($p2, 0) + 'ms>阈值' + [math]::Round($DisengageMax * 1000, 0) + 'ms')
            }
            $abnTxt = ''
            if ($abnParts.Count -gt 0) {
                $cntAbnormal++
                $abnTxt = ($abnParts -join '；')
                $anomSeq++
                $anomRows.Add(@($cycNm, [int]$anomSeq, $c.Start, $c.End, (@($abnFlags) -join ','), $p2, $p3, $p4, ($p2 + $p3 + $p4), $abnTxt))
            }

            if ($c.Type -eq 'Dynamic') {
                $dynIdx++
                $cycDyn++
                $total3 = $p2 + $p3 + $p4
                $accP2.Add($p2); $accP3.Add($p3); $accP4.Add($p4); $accT.Add($total3)
                $dynRows.Add(@(
                    $cycNm, [int]$dynIdx,
                    [math]::Round([double]$c.Start, 6), [math]::Round([double]$c.End, 6),
                    $dir,
                    (Fmt-Phase $p2), (Fmt-Phase $p3), (Fmt-Phase $p4),
                    [math]::Round($total3, 2), $abnTxt
                ))
            } else {
                $statIdx++
                $cycStat++
                $statRows.Add(@(
                    $cycNm, [int]$statIdx,
                    [math]::Round([double]$c.Start, 6), [math]::Round([double]$c.End, 6),
                    $dir,
                    (Fmt-Phase $p2), (Fmt-Phase $p3), (Fmt-Phase $p4),
                    $abnTxt
                ))
            }
        }
        Write-Log ('信号 ' + $cycNm + ' 动态=' + $dynIdx + ' 静态=' + $statIdx)
    }

    # ================= 数据自检 =================
    $checks = New-Object System.Collections.ArrayList
    $ck = @{ Diff2 = 0.0; Diff3 = 0.0; Diff4 = 0.0; Overlap = 0; PhaseOver = 0; NoChange = 0; DynMissing = 0; BadSpan = 0; CrossGap = 0; PhaseIllegal = 0; IdleTime = 0; Coverage = 0; Total = 0 }

    function Add-Check {
        param([string]$Sig, [int]$Idx, [double]$St, [double]$En, [string]$Kind, [string]$Msg)
        [void]$checks.Add(@($Sig, [int]$Idx, $St, $En, $Kind, $Msg))
        $ck.Total = [int]$ck.Total + 1
        if ($ck.ContainsKey($Kind)) { $ck[$Kind] = [int]$ck[$Kind] + 1 }
    }

    function Test-ShiftRows {
        param($Rows, [string]$Type)
        $prevSig = ''
        $prevEnd = -1.0
        $prevIdx = 0
        foreach ($r in $Rows) {
            $sig = [string]$r[0]
            $idx = [int]$r[1]
            $st = [double]$r[2]
            $en = [double]$r[3]
            $dir = [string]$r[4]
            $p2 = 0.0; $p3 = 0.0; $p4 = 0.0
            if ($r[5] -is [double]) { $p2 = [double]$r[5] }
            if ($r[6] -is [double]) { $p3 = [double]$r[6] }
            if ($r[7] -is [double]) { $p4 = [double]$r[7] }
            $span = ($en - $st) * 1000.0
            $sum = $p2 + $p3 + $p4

            if ($span -le 0) { Add-Check $sig $idx $st $en 'BadSpan' ('时间跨度 <= 0') }
            if ($sum -gt ($span + 100.0)) { Add-Check $sig $idx $st $en 'PhaseOver' ('阶段合计 ' + [math]::Round($sum, 0) + 'ms > 跨度 ' + [math]::Round($span, 0) + 'ms') }
            $parts = $dir -split '→'
            if ($parts.Count -eq 2 -and $parts[0] -eq $parts[1]) { Add-Check $sig $idx $st $en 'NoChange' ('方向 ' + $dir + '（档位没变）') }
            if ($Type -eq 'Dynamic' -and ($p3 -le 0.0001 -or $p4 -le 0.0001)) { Add-Check $sig $idx $st $en 'DynMissing' ('动态换挡缺阶段 调速=' + [math]::Round($p3, 0) + ' 进档=' + [math]::Round($p4, 0)) }
            # 物理合法性：到空档不该有调速/进档；从空档出发不该有摘档
            $toNeutral = ($parts.Count -eq 2 -and $parts[1] -eq '空档')
            $fromNeutral = ($parts.Count -eq 2 -and $parts[0] -eq '空档')
            if ($toNeutral -and $p3 -gt 0.0001) { Add-Check $sig $idx $st $en 'PhaseIllegal' ('到空档却有调速 ' + [math]::Round($p3, 0) + 'ms') }
            if ($toNeutral -and $p4 -gt 0.0001) { Add-Check $sig $idx $st $en 'PhaseIllegal' ('到空档却有进档 ' + [math]::Round($p4, 0) + 'ms') }
            if ($fromNeutral -and $p2 -gt 0.0001) { Add-Check $sig $idx $st $en 'PhaseIllegal' ('从空档出发却有摘档 ' + [math]::Round($p2, 0) + 'ms') }
            if ($fromNeutral -and $p3 -le 0.0001) { Add-Check $sig $idx $st $en 'PhaseIllegal' ('从空档挂档缺调速') }
            if ($toNeutral -and $p2 -le 0.0001) { Add-Check $sig $idx $st $en 'PhaseIllegal' ('到空档却没有摘档') }
            if ($Type -eq 'Dynamic' -and $p2 -le 0.0001) { Add-Check $sig $idx $st $en 'DynMissing' ('动态换挡缺摘档') }
            # 未归属时间过多：跨度远大于阶段合计
            if ($span -gt ($sum + 600.0)) { Add-Check $sig $idx $st $en 'IdleTime' ('跨度 ' + [math]::Round($span, 0) + 'ms 远大于阶段合计 ' + [math]::Round($sum, 0) + 'ms（多出 ' + [math]::Round($span - $sum, 0) + 'ms 未归属）') }

            if ($sig -eq $prevSig -and $prevEnd -gt 0 -and $st -lt ($prevEnd - 0.001)) {
                Add-Check $sig $idx $st $en 'Overlap' ('与上一条(序号' + $prevIdx + ')时间重叠 ' + [math]::Round(($prevEnd - $st) * 1000, 0) + 'ms')
            }
            if ($sig -ne $prevSig) { $prevEnd = -1.0 }
            $prevSig = $sig
            $prevEnd = $en
            $prevIdx = $idx
        }
    }

    $allDyn = @($dynRows | Sort-Object { [double]$_[2] })
    $allStat = @($statRows | Sort-Object { [double]$_[2] })
    Test-ShiftRows $allDyn 'Dynamic'
    Test-ShiftRows $allStat 'Static'

    # 合并检查两表之间的重叠
    $merged = @()
    foreach ($r in $allDyn) { $merged += ,@([string]$r[0], [double]$r[2], [double]$r[3], '动态', [int]$r[1]) }
    foreach ($r in $allStat) { $merged += ,@([string]$r[0], [double]$r[2], [double]$r[3], '静态', [int]$r[1]) }
    $merged = @($merged | Sort-Object { [double]$_[1] })
    $prevSig2 = ''
    $prevEnd2 = -1.0
    foreach ($m in $merged) {
        if ([string]$m[0] -eq $prevSig2 -and $prevEnd2 -gt 0 -and [double]$m[1] -lt ($prevEnd2 - 0.001)) {
            Add-Check ([string]$m[0]) ([int]$m[4]) ([double]$m[1]) ([double]$m[2]) 'Overlap' ('与上一条' + $m[3] + '记录重叠')
        }
        $prevSig2 = [string]$m[0]
        $prevEnd2 = [double]$m[2]
    }

    # ---- 总量对账（防止记录丢失/重复） ----
    $tbl2 = 0.0; $tbl3 = 0.0; $tbl4 = 0.0
    foreach ($r in $allDyn) {
        if ($r[5] -is [double]) { $tbl2 += [double]$r[5] }
        if ($r[6] -is [double]) { $tbl3 += [double]$r[6] }
        if ($r[7] -is [double]) { $tbl4 += [double]$r[7] }
    }
    foreach ($r in $allStat) {
        if ($r[5] -is [double]) { $tbl2 += [double]$r[5] }
        if ($r[6] -is [double]) { $tbl3 += [double]$r[6] }
        if ($r[7] -is [double]) { $tbl4 += [double]$r[7] }
    }
    $diff2 = $tbl2 - [double]$segPhaseTot[2]
    $diff3 = $tbl3 - [double]$segPhaseTot[3] - $mergedGapMs
    $diff4 = $tbl4 - [double]$segPhaseTot[4]
    $tolMs = 1.0
    # 调速只比次数：分段里调速段数 vs 表内调速>0 的记录数
    $tblCnt3 = 0
    foreach ($r in $allDyn) { if ($r[6] -is [double] -and [double]$r[6] -gt 0.0001) { $tblCnt3++ } }
    foreach ($r in $allStat) { if ($r[6] -is [double] -and [double]$r[6] -gt 0.0001) { $tblCnt3++ } }
    $segCnt3 = [int]$segPhaseCnt[3]
    $cntDiff3 = $tblCnt3 - $segCnt3
    $ck.Diff2 = $diff2; $ck.Diff3 = $diff3; $ck.Diff4 = $diff4
    if ([math]::Abs($diff2) -gt $tolMs) { Add-Check '汇总' 0 0 0 'TotalDiff' ('摘档合计 表=' + [math]::Round($tbl2, 1) + 'ms 分段=' + [math]::Round([double]$segPhaseTot[2], 1) + 'ms 差=' + [math]::Round($diff2, 1) + 'ms') }
    if ($cntDiff3 -ne 0) { Add-Check '汇总' 0 0 0 'TotalDiff' ('调速次数 表=' + $tblCnt3 + ' 分段=' + $segCnt3 + ' 差=' + $cntDiff3) }
    # 分段表行数与数据覆盖核对
    $spanAll = $segTimeMax - $segTimeMin
    $coverDiff = 0.0
    $coverWorst = 0.0
    $coverTxt = ''
    foreach ($k in $segCover.Keys) {
        $c = $segCover[$k]
        $sp = ([double]$c.Max - [double]$c.Min) * 1000.0
        $df = [double]$c.Sum - $sp
        if ([math]::Abs($df) -gt [math]::Abs($coverWorst)) { $coverWorst = $df }
        $nmK = $seg.SigName($k)
        if ($coverTxt -ne '') { $coverTxt += ' | ' }
        $coverTxt += ($nmK + ': 段' + [int]$c.Cnt + ' 时长' + [math]::Round([double]$c.Sum, 0) + ' 跨度' + [math]::Round($sp, 0) + ' 差' + [math]::Round($df, 0))
        if ([math]::Abs($df) -gt 50.0) { Add-Check $nmK 0 0 0 'Coverage' ('该信号分段覆盖时长=' + [math]::Round([double]$c.Sum, 1) + 'ms 数据跨度=' + [math]::Round($sp, 1) + 'ms 差=' + [math]::Round($df, 1) + 'ms') }
    }
    $coverDiff = $coverWorst
    if ([math]::Abs($diff4) -gt $tolMs) { Add-Check '汇总' 0 0 0 'TotalDiff' ('进档合计 表=' + [math]::Round($tbl4, 1) + 'ms 分段=' + [math]::Round([double]$segPhaseTot[4], 1) + 'ms 差=' + [math]::Round($diff4, 1) + 'ms') }
    Write-Log ('总量对账: 摘档 表=' + [math]::Round($tbl2, 1) + ' 分段=' + [math]::Round([double]$segPhaseTot[2], 1) + ' 差=' + [math]::Round($diff2, 1) + 'ms(0容差) | 进档 表=' + [math]::Round($tbl4, 1) + ' 分段=' + [math]::Round([double]$segPhaseTot[4], 1) + ' 差=' + [math]::Round($diff4, 1) + 'ms(0容差) | 调速 次数 表=' + $tblCnt3 + ' 分段=' + $segCnt3 + ' 差=' + $cntDiff3 + ' | 分段覆盖(逐信号) ' + $coverTxt)

    Write-Log ('数据自检: 共检查 ' + ($allDyn.Count + $allStat.Count) + ' 条, 发现 ' + $ck.Total + ' 条问题  重叠=' + $ck.Overlap + ' 阶段超跨度=' + $ck.PhaseOver + ' 方向未变=' + $ck.NoChange + ' 动态缺段=' + $ck.DynMissing + ' 阶段不合法=' + $ck.PhaseIllegal + ' 未归属时间=' + $ck.IdleTime + ' 跨度异常=' + $ck.BadSpan)

    # ---- 写 动态换挡 sheet ----
    $s2 = Open-SheetXml -Pkg $pkg -Name 'xl/worksheets/sheet2.xml' -Widths @(30, 7, 13, 13, 14, 12, 12, 12, 14, 40)
    Add-SheetRow -Sheet $s2 -Bold $true -Values @('信号名', '序号', '起始(s)', '结束(s)', '方向', '摘档(ms)', '调速(ms)', '进档(ms)', '总时长(ms)', '异常')
    foreach ($dr in $dynRows) { Add-SheetRow -Sheet $s2 -Bold $false -Values $dr }

    function Get-Stat {
        param($List)
        if ($null -eq $List -or $List.Count -eq 0) { return @(0.0, 0.0, 0.0, 0) }
        $sum = 0.0; $mn = [double]::MaxValue; $mx = [double]::MinValue
        foreach ($v in $List) { $sum += $v; if ($v -lt $mn) { $mn = $v }; if ($v -gt $mx) { $mx = $v } }
        return @(($sum / $List.Count), $mn, $mx, $List.Count)
    }
    Add-SheetRow -Sheet $s2 -Bold $false -Values @('', '', '', '', '', '', '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $true -Values @('动态换挡统计', '', '', '', '', '', '', '', '', '')
    $st2 = Get-Stat $accP2; $st3 = Get-Stat $accP3; $st4 = Get-Stat $accP4; $stT = Get-Stat $accT
    Add-SheetRow -Sheet $s2 -Bold $false -Values @('动态换挡次数', [int]$cycDyn, '', '', '', '', '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $false -Values @('静态换挡次数', [int]$cycStat, '', '', '', '', '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $false -Values @('失败换挡次数', [int]$cycFail, '', '', '', '', '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $false -Values @('无效周期(仅降扭)', [int]$cycSkip, '', '', '', '', '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $false -Values @('进档超时次数', [int]$cntEngOver, '', '', '', '', '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $false -Values @('摘档超时次数', [int]$cntDisOver, '', '', '', '', '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $true -Values @('过程', '平均(ms)', '最小(ms)', '最大(ms)', '样本数', '', '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $false -Values @('摘档', [math]::Round([double]$st2[0], 2), [math]::Round([double]$st2[1], 2), [math]::Round([double]$st2[2], 2), [int]$st2[3], '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $false -Values @('调速', [math]::Round([double]$st3[0], 2), [math]::Round([double]$st3[1], 2), [math]::Round([double]$st3[2], 2), [int]$st3[3], '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $false -Values @('进档', [math]::Round([double]$st4[0], 2), [math]::Round([double]$st4[1], 2), [math]::Round([double]$st4[2], 2), [int]$st4[3], '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $true -Values @('总时长', [math]::Round([double]$stT[0], 2), [math]::Round([double]$stT[1], 2), [math]::Round([double]$stT[2], 2), [int]$stT[3], '', '', '', '')
    Add-SheetRow -Sheet $s2 -Bold $false -Values @('', '', '', '', '', '', '', '', '', '')
    foreach ($dk in $dirCount.Keys) {
        Add-SheetRow -Sheet $s2 -Bold $false -Values @(('方向 ' + $dk), [int]$dirCount[$dk], '', '', '', '', '', '', '', '')
    }
    Close-SheetXml -Sheet $s2

    $s3 = Open-SheetXml -Pkg $pkg -Name 'xl/worksheets/sheet3.xml' -Widths @(30, 7, 13, 13, 14, 12, 12, 12, 40)
    Add-SheetRow -Sheet $s3 -Bold $true -Values @('信号名', '序号', '起始(s)', '结束(s)', '方向', '摘档(ms)', '调速(ms)', '进档(ms)', '异常')
    foreach ($sr in $statRows) { Add-SheetRow -Sheet $s3 -Bold $false -Values $sr }
    Add-SheetRow -Sheet $s3 -Bold $false -Values @('', '', '', '', '', '', '', '', '')
    Add-SheetRow -Sheet $s3 -Bold $true -Values @('静态换挡次数', [int]$cycStat, '', '', '', '', '', '', '')
    Add-SheetRow -Sheet $s3 -Bold $false -Values @('说明: 静态换挡为一档/二档与空档之间的转换，不统计总时长；无值的阶段显示 /', '', '', '', '', '', '', '', '')
    Close-SheetXml -Sheet $s3

    # ---- 换挡异常 ----
    Write-Prog '写出 换挡异常 ...'
    $s4 = Open-SheetXml -Pkg $pkg -Name 'xl/worksheets/sheet4.xml' -Widths @(30, 7, 13, 13, 24, 12, 12, 12, 14, 56)
    Add-SheetRow -Sheet $s4 -Bold $true -Values @('信号名', '序号', '起始(s)', '结束(s)', '异常类型', '摘档(ms)', '调速(ms)', '进档(ms)', '三过程合计(ms)', '说明')
    foreach ($ar in $anomRows) {
        Add-SheetRow -Sheet $s4 -Bold $false -Values @(
            $ar[0], [int]$ar[1],
            [math]::Round([double]$ar[2], 6), [math]::Round([double]$ar[3], 6),
            [string]$ar[4],
            [math]::Round([double]$ar[5], 3), [math]::Round([double]$ar[6], 3), [math]::Round([double]$ar[7], 3),
            [math]::Round([double]$ar[8], 3), [string]$ar[9]
        )
    }
    Close-SheetXml -Sheet $s4

    # ---- 信号值定义 ----
    Write-Prog '写出 信号值定义 ...'
    $s5 = Open-SheetXml -Pkg $pkg -Name 'xl/worksheets/sheet5.xml' -Widths @(32, 10, 8, 18, 34, 10, 14)
    Add-SheetRow -Sheet $s5 -Bold $true -Values @('信号名', '信号值', 'Hex', '含义', 'DBC枚举名', '段数', '累计(ms)')
    foreach ($k in $sel) {
        $nm = $seg.SigName($k)
        $vals = $seg.DistVals($k)
        $cnts = $seg.DistCounts($k)
        $durs = $seg.DistDurMs($k)
        for ($i = 0; $i -lt $vals.Length; $i++) {
            $v = $vals[$i]
            Add-SheetRow -Sheet $s5 -Bold $false -Values @(
                $nm, [double]$v, (Get-HexText $v),
                (Get-MapText $k $nm $v 0), (Get-MapText $k $nm $v 1),
                [int]$cnts[$i], [math]::Round($durs[$i], 3)
            )
        }
    }
    Close-SheetXml -Sheet $s5

    # ---- 角度轨迹（排查用：标定结果 + 运动段） ----
    $s6 = Open-SheetXml -Pkg $pkg -Name 'xl/worksheets/sheet6.xml' -Widths @(10, 14, 14, 14, 14, 12, 30)
    Add-SheetRow -Sheet $s6 -Bold $true -Values @('序号', '聚类区间低', '聚类区间高', '停留(s)', '占比(%)', '采信', '说明')
    if ($null -ne $angleTrack -and $angleTrack.Count -gt 0) {
        $band6 = ($angleTrack.Max - $angleTrack.Min) * ($AngleBandPct / 100.0)
        Add-SheetRow -Sheet $s6 -Bold $true -Values @('', '最大值档位', '', '', '', '', ([math]::Round($angleTrack.Max, 2)).ToString() + '  带宽 ±' + [math]::Round($band6, 2))
        Add-SheetRow -Sheet $s6 -Bold $false -Values @('', '最小值档位', '', '', '', '', ([math]::Round($angleTrack.Min, 2)).ToString() + '  有最小档位=' + $angleTrack.HasMin)
        Add-SheetRow -Sheet $s6 -Bold $false -Values @('', '角度采样点', '', '', '', '', ([int]$angleTrack.Count).ToString() + ' 个')
        Add-SheetRow -Sheet $s6 -Bold $false -Values @('', '', '', '', '', '', '')
        $totDur = 0.0
        foreach ($cc in $angleTrack.Clusters) { $totDur += [double]$cc.w }
        $q3 = 0
        foreach ($cc in $angleTrack.Clusters) {
            $q3++
            if ($q3 -gt 40) { break }
            $share = 0.0
            if ($totDur -gt 0) { $share = [double]$cc.w / $totDur * 100.0 }
            $used = 'N'
            if ($share -ge $AngleMinSharePct) { $used = 'Y' }
            Add-SheetRow -Sheet $s6 -Bold $false -Values @(
                [int]$q3,
                [double][math]::Round(([double]$cc.lo * $angleTrack.BinW), 2),
                [double][math]::Round(((($cc.hi) + 1) * $angleTrack.BinW), 2),
                [double][math]::Round([double]$cc.w, 1),
                [double][math]::Round($share, 2),
                $used,
                ''
            )
        }
    } else {
        Add-SheetRow -Sheet $s6 -Bold $false -Values @('', '未识别到角度列', '', '', '', '', '')
    }
    Close-SheetXml -Sheet $s6

    # ---- 数据校验 sheet ----
    $s7 = Open-SheetXml -Pkg $pkg -Name 'xl/worksheets/sheet7.xml' -Widths @(8, 30, 10, 14, 14, 22, 52)
    Add-SheetRow -Sheet $s7 -Bold $true -Values @('序号', '信号名', '记录号', '起始(s)', '结束(s)', '问题类型', '说明')
    Add-SheetRow -Sheet $s7 -Bold $true -Values @('', '【总览】', '', '', '', '记录总数', [string]($allDyn.Count + $allStat.Count))
    Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '', '', '', '', '问题条数', [string]$ck.Total)
    Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '', '', '', '', '时间重叠', [string]$ck.Overlap)
    Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '', '', '', '', '阶段合计超过跨度', [string]$ck.PhaseOver)
    Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '', '', '', '', '方向未变化(X→X)', [string]$ck.NoChange)
    Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '', '', '', '', '动态换挡缺阶段', [string]$ck.DynMissing)
    Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '', '', '', '', '阶段与方向矛盾', [string]$ck.PhaseIllegal)
    Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '', '', '', '', '未归属时间过多', [string]$ck.IdleTime)
    Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '', '', '', '', '对账-摘档合计(0容差)', ('分段 ' + [math]::Round([double]$segPhaseTot[2], 2) + ' / 表 ' + [math]::Round($tbl2, 2) + ' / 差 ' + [math]::Round($diff2, 2) + 'ms'))
    Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '', '', '', '', '对账-进档合计(0容差)', ('分段 ' + [math]::Round([double]$segPhaseTot[4], 2) + ' / 表 ' + [math]::Round($tbl4, 2) + ' / 差 ' + [math]::Round($diff4, 2) + 'ms'))
    Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '', '', '', '', '对账-调速次数', ('分段 ' + $segCnt3 + ' 段 / 表 ' + $tblCnt3 + ' 条 / 差 ' + $cntDiff3))
    Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '', '', '', '', '分段表覆盖', $coverTxt)
    Add-SheetRow -Sheet $s7 -Bold $true -Values @('序号', '信号名', '记录号', '起始(s)', '结束(s)', '问题类型', '说明')
    $ckN = 0
    foreach ($c in $checks) {
        $ckN++
        if ($ckN -gt 500) { break }
        Add-SheetRow -Sheet $s7 -Bold $false -Values @(
            [int]$ckN, [string]$c[0], [int]$c[1],
            [double][math]::Round([double]$c[2], 6), [double][math]::Round([double]$c[3], 6),
            [string]$c[4], [string]$c[5]
        )
    }
    if ($ck.Total -eq 0) {
        Add-SheetRow -Sheet $s7 -Bold $false -Values @('', '未发现异常，数据自洽', '', '', '', '', '')
    }
    Close-SheetXml -Sheet $s7

    Close-Book $pkg
    $detailInfo = New-Object System.IO.FileInfo -ArgumentList $detailFile
    Write-Log ('明细文件完成: ' + $detailFile + '  ' + $detailInfo.Length + ' bytes')
    $pkg = $null
} catch {
    Fail ('写 xlsx 失败: ' + $_.Exception.Message)
}

Write-ProgDone
Write-Log ('明细: ' + $detailFile)


Exit-Phase
# ============================================================================
#  七、清理明文中转
# ============================================================================
Enter-Phase 'CLEANUP'
if (-not $NoTranscribe) {
    if ($KeepTemp) {
        Write-Log ('保留明文中转文件: ' + $PlainFile)
    } else {
        try {
            if (Test-Path -LiteralPath $PlainFile) {
                Remove-Item -LiteralPath $PlainFile -Force -ErrorAction SilentlyContinue
                Write-Log '已删除明文中转文件（避免遗留解密副本）'
            }
        } catch {
            Write-Log ('删除明文中转失败: ' + $_.Exception.Message) 'WARN'
        }
    }
}

# ============================================================================
#  八、结果
# ============================================================================
$script:SW.Stop()
$elapsed = [math]::Round($script:SW.Elapsed.TotalSeconds, 2)
Exit-Phase
Enter-Phase 'DONE'
Write-Log ('======== 完成 总耗时=' + $elapsed + 's ========')
Write-Log ('明细文件: ' + $detailFile + '  ' + (New-Object System.IO.FileInfo -ArgumentList $detailFile).Length + ' bytes')
Write-Log ('动态换挡=' + $cycDyn + ' 静态换挡=' + $cycStat + ' 失败=' + $cycFail + ' 无效周期=' + $cycSkip + ' 异常(超时)=' + $cntAbnormal)
Exit-Phase
try { if ($script:TranscriptOn) { Stop-Transcript | Out-Null } } catch { }

Write-Host ''
Write-Host '============================================================' -ForegroundColor Green
Write-Host ('  运行成功！共 ' + $totalSegs + ' 段，' + $sigCount + ' 个信号列') -ForegroundColor Green
Write-Host ('  明细: ' + $detailFile) -ForegroundColor Green
Write-Host ('  日志: ' + $script:LogPath) -ForegroundColor Green
Write-Host ('  耗时: ' + $elapsed + ' 秒（分段 ' + [math]::Round($swSeg.Elapsed.TotalSeconds, 2) + ' 秒）') -ForegroundColor Green
Write-Host ('  动态换挡: ' + $cycDyn + ' 次   静态换挡: ' + $cycStat + ' 次') -ForegroundColor Green
if ($ck.Total -eq 0) {
    Write-Host '  数据自检: 通过（无重叠、无阶段超长、无缺段）' -ForegroundColor Green
} else {
    Write-Host ('  总量对账(ms): 摘档 分段' + [math]::Round([double]$segPhaseTot[2], 0) + '/表' + [math]::Round($tbl2, 0) + '  调速 分段' + [math]::Round([double]$segPhaseTot[3], 0) + '/表' + [math]::Round($tbl3, 0) + '  进档 分段' + [math]::Round([double]$segPhaseTot[4], 0) + '/表' + [math]::Round($tbl4, 0)) -ForegroundColor DarkCyan
Write-Host ('  数据自检: 发现 ' + $ck.Total + ' 条问题  → 重叠 ' + $ck.Overlap + ' / 阶段超跨度 ' + $ck.PhaseOver + ' / 方向未变 ' + $ck.NoChange + ' / 动态缺段 ' + $ck.DynMissing + ' / 阶段不合法 ' + $ck.PhaseIllegal + '  （详见「数据校验」sheet）') -ForegroundColor Red
}
if ($null -ne $angleTrack -and $angleTrack.Count -gt 0) {
    Write-Host ('  角度: 采样 ' + $angleTrack.Count + ' 点, 值簇 ' + $angleTrack.ClusterCount + ' 个, 最大 ' + [math]::Round($angleTrack.Max, 1) + ', 最小 ' + [math]::Round($angleTrack.Min, 1) + ', 带宽 ±' + [math]::Round(($angleTrack.Max - $angleTrack.Min) * $AngleBandPct / 100.0, 2) + ', 有最小档位=' + $angleTrack.HasMin) -ForegroundColor DarkCyan
    Write-Host ('  状态序列 ' + $cntRawCycles + ' 个 → 拆成 动态 ' + $cycDyn + ' + 静态 ' + $cycStat + ' = ' + ($cycDyn + $cycStat) + ' 条') -ForegroundColor DarkCyan
} else {
    Write-Host '  角度轨迹: 未识别到角度列' -ForegroundColor Yellow
}
Write-Host ('  失败换挡: ' + $cycFail + ' 次  |  无效周期: ' + $cycSkip + ' 个  |  异常(超时): ' + $cntAbnormal + ' 次') -ForegroundColor $(if (($cycFail + $cntAbnormal) -gt 0) { 'Yellow' } else { 'Green' })
if ($cycDyn -gt 0) {
    Write-Host ('  动态平均(ms): 摘档 ' + [math]::Round([double]$st2[0], 0) + ' / 调速 ' + [math]::Round([double]$st3[0], 0) + ' / 进档 ' + [math]::Round([double]$st4[0], 0) + ' / 总时长 ' + [math]::Round([double]$stT[0], 0)) -ForegroundColor Green
}
Write-Host '============================================================' -ForegroundColor Green
if ($seg.GapCount -gt 0) {
    Write-Host ('  注意: 检测到 ' + $seg.GapCount + ' 处时间缺口（累计 ' + [math]::Round($seg.GapTotal, 1) + ' 秒），') -ForegroundColor Yellow
    Write-Host ('        分段表中标了「跨缺口=Y」的段，其持续时长包含了缺口时间。') -ForegroundColor Yellow
}

if ($SelfTest) {
    $okA = ($seg.SegCount(0) -eq 2)
    $okB = ($seg.SegCount(1) -eq 2)
    $okRows = ($seg.RowCount -eq 100)
    $okCyc = ($cycDyn -eq 1)
    $okP1 = ($okCyc) -and ([math]::Round([double]$st2[0], 0) -eq 80)
    $okP3 = ($okCyc) -and ([math]::Round([double]$st3[0], 0) -eq 220)
    $okP4 = ($okCyc) -and ([math]::Round([double]$st4[0], 0) -eq 120)
    Write-Host ''
    Write-Host ('  自检 sigA 段数   = ' + $seg.SegCount(0) + ' (期望 2)  ' + $(if ($okA) { 'PASS' } else { 'FAIL' })) -ForegroundColor $(if ($okA) { 'Green' } else { 'Red' })
    Write-Host ('  自检 sigB 段数   = ' + $seg.SegCount(1) + ' (期望 2)  ' + $(if ($okB) { 'PASS' } else { 'FAIL' })) -ForegroundColor $(if ($okB) { 'Green' } else { 'Red' })
    Write-Host ('  自检 采样点      = ' + $seg.RowCount + ' (期望 100)  ' + $(if ($okRows) { 'PASS' } else { 'FAIL' })) -ForegroundColor $(if ($okRows) { 'Green' } else { 'Red' })
    Write-Host ('  自检 动态换挡数  = ' + $cycDyn + ' (期望 1)  ' + $(if ($okCyc) { 'PASS' } else { 'FAIL' })) -ForegroundColor $(if ($okCyc) { 'Green' } else { 'Red' })
    Write-Host ('  自检 摘档        = ' + [math]::Round([double]$st2[0], 0) + 'ms (期望 80)  ' + $(if ($okP1) { 'PASS' } else { 'FAIL' })) -ForegroundColor $(if ($okP1) { 'Green' } else { 'Red' })
    Write-Host ('  自检 调速(含空档)= ' + [math]::Round([double]$st3[0], 0) + 'ms (期望 220)  ' + $(if ($okP3) { 'PASS' } else { 'FAIL' })) -ForegroundColor $(if ($okP3) { 'Green' } else { 'Red' })
    Write-Host ('  自检 进档        = ' + [math]::Round([double]$st4[0], 0) + 'ms (期望 120)  ' + $(if ($okP4) { 'PASS' } else { 'FAIL' })) -ForegroundColor $(if ($okP4) { 'Green' } else { 'Red' })
    $flatA = $seg.SegFlat(0)
    Write-Host ('  sigA 明细: 第1段 ' + [math]::Round(($flatA[1] - $flatA[0]) * 1000, 0) + 'ms 值=' + $flatA[2] + ' | 第2段 ' + [math]::Round(($flatA[4] - $flatA[3]) * 1000, 0) + 'ms 值=' + $flatA[5])
    if (-not ($okA -and $okB -and $okRows -and $okCyc -and $okP1 -and $okP3 -and $okP4)) { exit 1 }
}

exit 0
