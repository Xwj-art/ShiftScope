# ============================================================================
#  signal_stats_35d.ps1  --  35D 换挡统计（档位信号驱动 · 多文件 · 40D 输出格式）
#
#  与旧版（signal_stats.ps1，角度驱动）的区别：
#    · 事件起点 = 目标档跳变；终点 = 当前档追上目标档        （不再用拨叉角度）
#    · 支持一次分析多个文件，每张表带「文件」列，不跨文件拼接
#    · 输出 6 个 sheet：换挡事件（含中后桥）、切换统计、过程时长汇总、
#                        状态分段、文件清单、数据校验
#    · 每个事件输出完整「状态序列」，未发生的阶段用 /
#
#  信号（中桥 / 后桥只差 T1 / T2 一个数字）：
#    目标档  TC1_T1_TrsmReqdGr   / TC1_T2_TrsmReqdGr
#    当前档  BTC2_T1_TrsmCurrGr  / BTC2_T2_TrsmCurrGr
#    状态    TCU1_GSEQva_e_GearShiftStat / TCU2_GSEQva_e_GearShiftStat
#
#  用法：
#    run.bat                            处理本目录全部 csv / ascii / txt
#    run.bat -InFile "D:\a.csv"         只处理一个文件
#    run.bat -NoTranscribe              输入已是明文，跳过 Excel 转写
#    run.bat -OutFile "D:\out.xlsx"     指定输出
# ============================================================================
param(
    [string]$InFile = '',
    [string]$OutFile = '',
    [string]$LogFile = '',
    [string]$ConfigFile = '',
    [string]$ValueMapFile = '',
    [double]$EventGap = -1,
    [double]$MinShiftMs = -1,
    [switch]$NoTranscribe,
    [switch]$KeepTemp,
    [switch]$NoProgress,
    [switch]$FunctionsOnly,
    [switch]$KillExcel
)

$script:SigStatsVer = '2026-12-14.1140'
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::GetEncoding(936) } catch { }
$utf8NoBom = New-Object System.Text.UTF8Encoding -ArgumentList $false
$utf8Bom = New-Object System.Text.UTF8Encoding -ArgumentList $true
$inv = [System.Globalization.CultureInfo]::InvariantCulture
$UNSET = [int]::MinValue

# xlsx 直写依赖 .NET 压缩程序集（PowerShell 5.1 需要显式加载，PS7 自带）
try { Add-Type -AssemblyName System.IO.Compression -ErrorAction SilentlyContinue } catch { }
try { Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue } catch { }

$script:LogPath = ''
$script:Phase = 'INIT'


# 引号感知的 CSV 拆分（C# 版，490 万行级别必须用它）
$script:CsvOk = $false
try {
    $csSrc = @'
public static class CsvUtil {
    // 拆分并 trim 每个字段（含引号），一次搞定
    public static string[] SplitTrim(string line, char delim) {
        string[] parts = Split(line, delim);
        for (int i = 0; i < parts.Length; i++) parts[i] = parts[i].Trim().Trim('"');
        return parts;
    }
    public static string[] Split(string line, char delim) {
        if (line == null) return new string[] { "" };
        if (line.IndexOf('"') < 0) return line.Split(delim);
        var list = new System.Collections.Generic.List<string>();
        var sb = new System.Text.StringBuilder();
        bool inQ = false;
        for (int i = 0; i < line.Length; i++) {
            char c = line[i];
            if (inQ) {
                if (c == '"') {
                    if (i + 1 < line.Length && line[i + 1] == '"') { sb.Append('"'); i++; }
                    else inQ = false;
                } else sb.Append(c);
            } else {
                if (c == '"') inQ = true;
                else if (c == delim) { list.Add(sb.ToString()); sb.Clear(); }
                else sb.Append(c);
            }
        }
        list.Add(sb.ToString());
        return list.ToArray();
    }
}
'@
    Add-Type -TypeDefinition $csSrc -Language CSharp -ErrorAction Stop
    $script:CsvOk = $true
} catch { }

# 兜底：C# 不可用时用 PowerShell 版（慢，仅用于小文件）
function Split-CsvLine {
    param([string]$Line, [char]$Delim)
    if ($script:CsvOk) { return ,([CsvUtil]::Split($Line, $Delim)) }
    if ($Line.IndexOf('"') -lt 0) { return ,($Line.Split($Delim)) }
    $out = New-Object System.Collections.ArrayList
    $sb = New-Object System.Text.StringBuilder
    $inQ = $false
    for ($i = 0; $i -lt $Line.Length; $i++) {
        $ch = $Line[$i]
        if ($inQ) {
            if ($ch -eq '"') {
                if ($i + 1 -lt $Line.Length -and $Line[$i + 1] -eq '"') { [void]$sb.Append('"'); $i++ }
                else { $inQ = $false }
            } else { [void]$sb.Append($ch) }
        } else {
            if ($ch -eq '"') { $inQ = $true }
            elseif ($ch -eq $Delim) { [void]$out.Add($sb.ToString()); [void]$sb.Clear() }
            else { [void]$sb.Append($ch) }
        }
    }
    [void]$out.Add($sb.ToString())
    return ,$out.ToArray()
}

# 分隔符探测：取 , \t ; | 中出现最多的（引号内的不算）
function Detect-Delim {
    param([string]$Line)
    $c = @{ ',' = 0; "`t" = 0; ';' = 0; '|' = 0 }
    $inQ = $false
    for ($i = 0; $i -lt $Line.Length; $i++) {
        $ch = $Line[$i]
        if ($ch -eq '"') { $inQ = -not $inQ; continue }
        if ($inQ) { continue }
        $k = [string]$ch
        if ($c.ContainsKey($k)) { $c[$k]++ }
    }
    $best = ','; $bestN = -1
    foreach ($k in @("`t", ';', '|', ',')) {
        if ($c[$k] -gt $bestN) { $bestN = $c[$k]; $best = $k }
    }
    if ($bestN -le 0) { return ',' }
    return [char]$best
}


# ============================ 日志 ============================
function Write-Log {
    param([string]$Msg, [string]$Level = 'INFO')
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss.fff')
    $line = '[' + $ts + '] [' + $Level.PadRight(5) + '] [' + $script:Phase.PadRight(11) + '] ' + $Msg
    Write-Host $line
    if ($script:LogPath -ne '') {
        try { [System.IO.File]::AppendAllText($script:LogPath, $line + "`r`n", $utf8NoBom) } catch { }
    }
}

function Enter-Phase { param([string]$Name) $script:Phase = $Name; Write-Log ('>> ' + $Name) }
function Exit-Phase { param([string]$Note = '') if ($Note -ne '') { Write-Log ('<< ' + $script:Phase + ' ' + $Note) } else { Write-Log ('<< ' + $script:Phase) } }

function Fail {
    param([string]$Msg)
    Write-Log $Msg 'ERROR'
    Write-Host ''
    Write-Host ('[失败] ' + $Msg) -ForegroundColor Red
    if ($script:LogPath -ne '') { Write-Host ('日志: ' + $script:LogPath) }
    exit 1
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

# ===================== 解析内核（C#）=====================
# 与 PowerShell 版逐条等价；490 万行级别必须用它
$script:CoreOk = $false
try {
    $coreSrc = @'
using System;
using System.Collections.Generic;
using System.IO;
using System.Text;

public class Seg35 {
    public string File; public double T0, T1;
    public string Val, Sched, Cur;
}
public class Ev35 {
    public string File; public double T0, T1;
    public int FromG, ToG; public bool Done;
    public string FromName = "", ToName = "";
    public string FromRaw = "", ToRaw = "";   // 原始归一值（98/-1 表示倒档）
    public List<int> CurSeen = new List<int>();
    // 状态驱动：本事件内各阶段（按出现顺序）及其累计时长
    public List<string> SeqVals = new List<string>();
    public Dictionary<string,double> Phases = new Dictionary<string,double>();
    public string RawAtStart = "";   // 事件起点那一行的原始文本（诊断用）
}
public class Side35 {
    public string StPrev = ""; public double StT0; public string StSched = "", StCur = "";
    public bool StActive; public double StZeroStart; public int StCount;
    public int SchedPrev = int.MinValue; public int CurPrev = int.MinValue;
    public string CurPrevS = "", ReqdPrevS = "";
    public int CurPrevOrd = int.MinValue, ReqdPrevOrd = int.MinValue;   // 档序号（-1/0/1/2...）
    public string CurPrevOrdS = "", ReqdPrevOrdS = "";
    public int ReqdPrevOrdLast = int.MinValue;                          // 仅用于调试追踪
    public int ReqdPrev2Ord = int.MinValue;                             // 变化前的目标档
    public int FromChainOrd = int.MinValue;                             // 链式起点档（首次用当前档信号初始化）
    public string FromChainRaw = "";                                    // 链式起点档原始值
    public int PendToOrd = int.MinValue; public string PendToRaw = "";   // 目标档已变，等待状态开始
    public Ev35 Ev;
    // 状态驱动的换挡检测
    public bool EvActive; public double EvT0; public string EvFromS = "", EvToS = "";
    public double EvPhaseStart; public string EvPhaseVal = ""; public double EvLastNonZero;
    public double EvZeroStart;
    public Dictionary<string,double> EvPhases; public List<string> EvSeq; public string EvRaw = "";
    public int EvToOrd = int.MinValue;   // 本事件的目标档序号（用于检测目标档变化）
    public double EvEndTs = 0.0;         // 状态回到 0 的时刻（事件结束时间）
    public string EvLastPhaseVal = "";   // 上一个已结算的阶段（空档补时用）
    public string EvFromRaw = "", EvToRaw = "";
}
public class As35 {
    public string Name; public bool Ok; public string Detail;
    public As35(string n, bool o, string d) { Name = n; Ok = o; Detail = d; }
}
public static class Parse35 {
    static void AddPhase(Side35 s, string val, double dur) {
        if (val == null || val.Length == 0 || val == "0" || dur <= 0) return;
        if (s.EvPhases == null) return;
        if (!s.EvPhases.ContainsKey(val)) s.EvPhases[val] = 0.0;
        s.EvPhases[val] += dur;
        if (s.EvSeq == null) s.EvSeq = new List<string>();
        if (s.EvSeq.Count == 0 || s.EvSeq[s.EvSeq.Count - 1] != val) s.EvSeq.Add(val);
    }
    static string TrimCell(string s) {
        if (s.Length == 0) return s;
        int a = 0, b = s.Length - 1;
        while (a <= b && char.IsWhiteSpace(s[a])) a++;
        while (b >= a && char.IsWhiteSpace(s[b])) b--;
        while (a <= b && s[a] == '"') a++;
        while (b >= a && s[b] == '"') b--;
        while (a <= b && char.IsWhiteSpace(s[a])) a++;
        while (b >= a && char.IsWhiteSpace(s[b])) b--;
        if (a > b) return "";
        if (a == 0 && b == s.Length - 1) return s;
        return s.Substring(a, b - a + 1);
    }
    static bool IsZeroLike(string s) {
        if (string.IsNullOrEmpty(s)) return false;
        int i = 0, n = s.Length;
        if (s[0] == '+' || s[0] == '-') i++;
        if (i >= n || s[i] != '0') return false;
        while (i < n && s[i] == '0') i++;
        if (i == n) return true;
        if (s[i] != '.') return false;
        i++;
        while (i < n && s[i] == '0') i++;
        return i == n;
    }
    static string[] SplitTrim(string line, char delim) {
        // 只有真的存在 "逗号被引号包住" 的情况才走引号解析；
        // 其余一律最朴素的 Split —— 与验证脚本一致，避免字段被吞
        string[] p;
        if (line.IndexOf('"') < 0 || line.IndexOf("\",\"") < 0) {
            p = line.Split(delim);
        } else {
            var list = new List<string>(); var sb = new StringBuilder(); bool inQ = false;
            for (int i = 0; i < line.Length; i++) {
                char c = line[i];
                if (inQ) {
                    if (c == '"') { if (i + 1 < line.Length && line[i + 1] == '"') { sb.Append('"'); i++; } else inQ = false; }
                    else sb.Append(c);
                } else {
                    if (c == '"') inQ = true;
                    else if (c == delim) { list.Add(sb.ToString()); sb.Clear(); }
                    else sb.Append(c);
                }
            }
            list.Add(sb.ToString()); p = list.ToArray();
        }
        for (int i = 0; i < p.Length; i++) p[i] = TrimCell(p[i]);
        return p;
    }
    static int PickCols35(string line, char delim, bool[] want, string[] fld) {
        for (int w = 0; w < want.Length; w++) if (want[w]) fld[w] = "";
        int col = 0, start = 0, len = line.Length;
        for (int i = 0; i <= len; i++) {
            if (i == len || line[i] == delim) {
                if (col < want.Length && want[col]) fld[col] = TrimCell(line.Substring(start, i - start));
                col++; start = i + 1;
            }
        }
        return col;
    }
    // 与 PS 的 Get-ValKey 等价：十进制/浮点/十六进制 -> 整数键；失败返回 int.MinValue
    public static int ToKey(string s) {
        if (s == null) return int.MinValue;
        var t = s.Trim().Trim('"').Trim();
        if (t.Length == 0) return int.MinValue;
        bool neg = false;
        if (t[0] == '-') { neg = true; t = t.Substring(1); }
        else if (t[0] == '+') { t = t.Substring(1); }
        if (t.Length > 2 && t[0] == '0' && (t[1] == 'x' || t[1] == 'X')) {
            long v;
            if (long.TryParse(t.Substring(2), System.Globalization.NumberStyles.HexNumber,
                              System.Globalization.CultureInfo.InvariantCulture, out v))
                return (int)(neg ? -v : v);
            return int.MinValue;
        }
        double d;
        if (double.TryParse(t, System.Globalization.NumberStyles.Float,
                            System.Globalization.CultureInfo.InvariantCulture, out d))
            return (int)(neg ? -d : d);
        return int.MinValue;
    }
    // 规范值：能解析成数的统一成整数文本（0x78 / 120 / 120.000000 -> "120"），否则原样
    public static string Canon(string s) {
        if (string.IsNullOrEmpty(s)) return "";
        int k = ToKey(s);
        if (k != int.MinValue) return k.ToString();
        return s.Trim().Trim('"').Trim();
    }
    static string CanonCached(string s, Dictionary<string,string> cache) {
        if (string.IsNullOrEmpty(s)) return "";
        string r;
        if (cache.TryGetValue(s, out r)) return r;
        r = Canon(s);
        cache[s] = r;
        return r;
    }
    static int GearNo(string raw, Dictionary<int,int> map, Dictionary<string,int> textMap, out bool known) {
        known = true;
        int k = ToKey(raw);
        if (k != int.MinValue) {
            int v;
            if (map.TryGetValue(k, out v)) return v;
            return int.MinValue;   // 数值但不在映射表 -> 未定义
        }
        if (textMap != null) {
            int kk;
            if (textMap.TryGetValue(raw, out kk)) {
                int v;
                if (map.TryGetValue(kk, out v)) return v;
            }
        }
        known = false;
        return int.MinValue;
    }
    // 独立的参照扫描：完全不复用主循环的代码，用于断言对比（两列合并一次读完）
    static string PickField(string line, char delim, int col) {
        int c = 0, start = 0, len = line.Length;
        for (int i = 0; i <= len; i++) {
            if (i == len || line[i] == delim) {
                if (c == col) return line.Substring(start, i - start);
                c++; start = i + 1;
            }
        }
        return null;
    }
    public static int[][] ScanCols(string path, Encoding enc, int skip, char delim, int col1, int col2) {
        if (col1 < 0 || col2 < 0) throw new IndexOutOfRangeException();
        int[] r1 = new int[3], r2 = new int[3];
        var seen1 = new Dictionary<string,int>();
        var seen2 = new Dictionary<string,int>();
        using (var sr = new StreamReader(path, enc, true, 1048576)) {
            for (int i = 0; i < skip; i++) { if (sr.EndOfStream) break; sr.ReadLine(); }
            while (!sr.EndOfStream) {
                var ln = sr.ReadLine();
                if (ln == null || ln.Length == 0) continue;
                var a = PickField(ln, delim, col1);
                if (a != null) {
                    var v = TrimCell(a);
                    if (v.Length > 0) {
                        r1[0]++;
                        if (!IsZeroLike(v)) r1[1]++;
                        if (!seen1.ContainsKey(v)) seen1[v] = 0;
                        seen1[v]++;
                    }
                }
                var b = PickField(ln, delim, col2);
                if (b != null) {
                    var v2 = TrimCell(b);
                    if (v2.Length > 0) {
                        r2[0]++;
                        if (!IsZeroLike(v2)) r2[1]++;
                        if (!seen2.ContainsKey(v2)) seen2[v2] = 0;
                        seen2[v2]++;
                    }
                }
            }
        }
        r1[2] = seen1.Count; r2[2] = seen2.Count;
        return new int[][] { r1, r2 };
    }

    public static void Run(
        string path, Encoding enc, int skipLines, char delim, int colCount,
        int cTime, int cStM, int cStR, int cRqM, int cRqR, int cCuM, int cCuR,
        Dictionary<int,int> currMap, Dictionary<int,int> reqdMap,
        Dictionary<string,int> currText, Dictionary<string,int> reqdText,
        double eventGap, string fileName,
        List<Seg35> segM, List<Seg35> segR, List<Ev35> evM, List<Ev35> evR,
        out int nRows, out double tFirst, out double tLast,
        out int shortRows, out int shortMax,
        out int changedM, out int changedR, out int badGear,
        out Dictionary<string,int> badRaw,
        out int rawRqM, out int rawRqR, out int rawCuM, out int rawCuR,
        out Dictionary<string,int> rqDist, out Dictionary<string,int> cuDist,
        out List<string> rqSamples, out List<string> cuSamples,
        out List<string> rowSamples, out Dictionary<int,int> csColNon, out Dictionary<int,int> csFieldHist,
        out List<string> trace, out List<As35> asserts,
        List<int> rqArr, List<int> cuArr, List<string> speedStates, List<string> disStates)
    {
        int nScan = 0; int dbgC6 = 0; int dbgC7 = 0;
        int st1Raw = 0; int st1Nz = 0;      // ① 原始单元格
        int st2Can = 0; int st2Nz = 0;      // ② Canon 之后
        int st3Ord = 0; int st3Zero = 0; int st3Undef = 0;  // ③ 映射成档序号
        int st4PrevNz = 0;                  // ④ 写入分段时(沿用后)非零的次数
        System.Collections.Generic.Dictionary<string,int> stSegDist = new System.Collections.Generic.Dictionary<string,int>();
        nRows = 0; tFirst = double.NaN; tLast = double.NaN;
        shortRows = 0; shortMax = 0; changedM = 0; changedR = 0; badGear = 0;
        badRaw = new Dictionary<string,int>();
        rawRqM = 0; rawRqR = 0; rawCuM = 0; rawCuR = 0;
        rqDist = new Dictionary<string,int>(); cuDist = new Dictionary<string,int>();
        rqSamples = new List<string>(); cuSamples = new List<string>();
        rowSamples = new List<string>(); trace = new List<string>(); asserts = new List<As35>();
        int trRow = 0, trC7 = 0, trC8 = 0, trOrd = 0, trSeg = 0;
        csColNon = new Dictionary<int,int>(); csFieldHist = new Dictionary<int,int>();

        var canonCache = new Dictionary<string,string>();
        string runRqVal = null, runCuVal = null;
        int runRqCnt = 0, runCuCnt = 0;
        var sides = new Side35[2];
        for (int i = 0; i < 2; i++) sides[i] = new Side35();
        int[] cSt = new int[] { cStM, cStR };
        int[] cRq = new int[] { cRqM, cRqR };
        int[] cCu = new int[] { cCuM, cCuR };
        List<Seg35>[] segs = new List<Seg35>[] { segM, segR };
        List<Ev35>[] evs = new List<Ev35>[] { evM, evR };

        try {
            var fi2 = new System.IO.FileInfo(path);
            string fp2 = "";
            using (var md5 = System.Security.Cryptography.MD5.Create())
            using (var fs2 = new System.IO.FileStream(path, System.IO.FileMode.Open, System.IO.FileAccess.Read, System.IO.FileShare.ReadWrite)) {
                var buf2 = new byte[1048576];
                int got = fs2.Read(buf2, 0, buf2.Length);
                var h = md5.ComputeHash(buf2, 0, got);
                var sbh = new StringBuilder();
                foreach (var bb in h) sbh.Append(bb.ToString("x2"));
                fp2 = sbh.ToString();
            }
            trace.Add("C# 实际打开: 长度=" + fi2.Length + "  前1MB-MD5=" + fp2 + "  编码=" + enc.WebName);
        } catch (Exception ex2) { trace.Add("C# 打开指纹失败: " + ex2.Message); }

        int maxCol = cTime;
        int[] wantList = new int[] { cTime, cStM, cStR, cRqM, cRqR, cCuM, cCuR, 6, 7 };
        for (int w = 0; w < wantList.Length; w++) if (wantList[w] > maxCol) maxCol = wantList[w];
        bool[] wantCols = new bool[maxCol + 1];
        for (int w = 0; w < wantList.Length; w++) if (wantList[w] >= 0) wantCols[wantList[w]] = true;
        string[] fld = new string[maxCol + 1];
        for (int w = 0; w < fld.Length; w++) fld[w] = "";
        using (var sr = new StreamReader(path, enc, true, 1048576)) {
            for (int i = 0; i < skipLines; i++) { if (sr.EndOfStream) break; sr.ReadLine(); }
            while (!sr.EndOfStream) {
                string ln = sr.ReadLine();
                if (ln == null) break;
                if (ln.Length == 0) continue;
                bool needFull = (nScan < 20000 || trRow < 20 || rowSamples.Count < 3);
                string[] tok;
                int fieldCount;
                if (needFull || ln.IndexOf('"') >= 0) {
                    tok = SplitTrim(ln, delim);
                    fieldCount = tok.Length;
                } else {
                    fieldCount = PickCols35(ln, delim, wantCols, fld);
                    tok = fld;
                }
                if (nScan < 20000) {
                    nScan++;
                    if (!csFieldHist.ContainsKey(tok.Length)) csFieldHist[tok.Length] = 0;
                    csFieldHist[tok.Length]++;
                    for (int zz = 0; zz < tok.Length; zz++) {
                        if (tok[zz].Length > 0) {
                            if (!csColNon.ContainsKey(zz)) csColNon[zz] = 0;
                            csColNon[zz]++;
                        }
                    }
                }
                if (dbgC6 < 5 && fieldCount > 6 && tok[6].Length > 0) {
                    dbgC6++;
                    rowSamples.Add("col6原始=[" + tok[6] + "] Canon=[" + Canon(tok[6]) + "] cRqM=" + cRqM);
                }
                if (dbgC7 < 3 && fieldCount > 7 && tok[7].Length > 0) {
                    dbgC7++;
                    rowSamples.Add("col7原始=[" + tok[7] + "] Canon=[" + Canon(tok[7]) + "] cCuM=" + cCuM);
                }
                if (trRow < 3) {
                    trace.Add("原文" + nRows + "=[" + (ln.Length > 300 ? ln.Substring(0, 300) : ln) + "]");
                }
                if (trRow < 20) {
                    trRow++;
                    var tb = new StringBuilder();
                    for (int zi = 0; zi < tok.Length; zi++) { if (zi>0) tb.Append(" | "); tb.Append("[").Append(zi).Append("]").Append(tok[zi]); }
                    trace.Add("行" + nRows + " 字段数=" + tok.Length + "  " + tb.ToString());
                }
                if (rowSamples.Count < 3) {
                    var sb2 = new StringBuilder();
                    for (int zi = 0; zi < tok.Length; zi++) {
                        if (zi > 0) sb2.Append("  ");
                        sb2.Append("[").Append(zi).Append("]=").Append(tok[zi]);
                    }
                    rowSamples.Add("字段数=" + tok.Length + "  " + sb2.ToString());
                }
                if (fieldCount <= cTime) continue;
                if (fieldCount < colCount) { shortRows++; if (fieldCount > shortMax) shortMax = fieldCount; }
                double ts;
                if (!double.TryParse(tok[cTime], System.Globalization.NumberStyles.Float,
                                     System.Globalization.CultureInfo.InvariantCulture, out ts)) continue;
                nRows++;
                if (double.IsNaN(tFirst)) tFirst = ts;
                tLast = ts;

                for (int b = 0; b < 2; b++) {
                    var t2 = sides[b];
                    // 若外部已预提取档位序号，直接使用（保证与探测脚本同一读取器）
                    int preRq = int.MinValue, preCu = int.MinValue;
                    if (b == 0 && rqArr != null && nRows - 1 < rqArr.Count) { preRq = rqArr[nRows - 1]; preCu = cuArr[nRows - 1]; }
                    string rqS = "";
                    string cuS = "";
                    if (b == 0 && rqArr != null) {
                        rqS = (preRq == int.MinValue) ? "" : preRq.ToString();
                        cuS = (preCu == int.MinValue) ? "" : preCu.ToString();
                    } else {
                        rqS = (cRq[b] >= 0 && fieldCount > cRq[b]) ? tok[cRq[b]] : "";
                        cuS = (cCu[b] >= 0 && fieldCount > cCu[b]) ? tok[cCu[b]] : "";
                    }
                    string stS = (cSt[b] >= 0 && fieldCount > cSt[b]) ? tok[cSt[b]] : "";
                    stS = CanonCached(stS, canonCache);
                    rqS = CanonCached(rqS, canonCache); cuS = CanonCached(cuS, canonCache);
                    if (b == 0) {
                        if (rqS.Length > 0) {
                            rawRqM++;
                            if (rqS == runRqVal) runRqCnt++;
                            else {
                                if (runRqCnt > 0) { if (!rqDist.ContainsKey(runRqVal)) rqDist[runRqVal] = 0; rqDist[runRqVal] += runRqCnt; }
                                runRqVal = rqS; runRqCnt = 1;
                            }
                            if (rqSamples.Count < 3) rqSamples.Add("@" + ts.ToString("0.###") + " [" + (ln.Length > 160 ? ln.Substring(0,160) : ln) + "]");
                        }
                        if (cuS.Length > 0) {
                            rawCuM++;
                            if (cuS == runCuVal) runCuCnt++;
                            else {
                                if (runCuCnt > 0) { if (!cuDist.ContainsKey(runCuVal)) cuDist[runCuVal] = 0; cuDist[runCuVal] += runCuCnt; }
                                runCuVal = cuS; runCuCnt = 1;
                            }
                            if (cuSamples.Count < 3) cuSamples.Add("@" + ts.ToString("0.###") + " [" + (ln.Length > 160 ? ln.Substring(0,160) : ln) + "]");
                        }
                    }
                    else { if (rqS.Length > 0) rawRqR++; if (cuS.Length > 0) rawCuR++; }
                    // 阶段① 原始单元格（只统计中桥一次）
                    if (b == 0 && cRqM >= 0 && fieldCount > cRqM) {
                        string c7r = TrimCell(tok[cRqM]);
                        if (c7r.Length > 0) {
                            st1Raw++;
                            if (!IsZeroLike(c7r)) st1Nz++;
                        }
                    }
                    // 阶段② Canon 之后（只统计中桥一次）
                    if (b == 0 && rqS.Length > 0) {
                        st2Can++;
                        if (!IsZeroLike(rqS)) st2Nz++;
                    }
                    // 每行每桥只查一次映射，结果复用于统计/追踪/主逻辑
                    int o1 = int.MinValue, o2 = int.MinValue;
                    if (rqS.Length > 0) { bool kk; o1 = GearNo(rqS, reqdMap, reqdText, out kk); }
                    if (cuS.Length > 0) { bool kk; o2 = GearNo(cuS, currMap, currText, out kk); }
                    if (b == 0) {
                        // 阶段③ 映射
                        if (rqS.Length > 0) {
                            if (o1 == int.MinValue) st3Undef++; else { st3Ord++; if (o1 == 0) st3Zero++; }
                        }
                        // 阶段④ 写入分段前的沿用值
                        if (t2.ReqdPrevOrd != int.MinValue && t2.ReqdPrevOrd != 0) st4PrevNz++;
                    }
                    if (trC7 < 40 && rqS.Length > 0) {
                        trC7++;
                        trace.Add("C7 t=" + ts.ToString("0.###") + " 原始=[" + rqS + "] 序号=" + (o1==int.MinValue?"未定义":o1.ToString()) + " -> ReqdPrevOrd=" + o1);
                    }
                    if (trC8 < 20 && cuS.Length > 0) {
                        trC8++;
                        trace.Add("C8 t=" + ts.ToString("0.###") + " 原始=[" + cuS + "] 序号=" + (o2==int.MinValue?"未定义":o2.ToString()));
                    }
                    // 稀疏导出：空 = 没有新上报，沿用上次的档序号
                    if (b == 0 && rqArr != null) {
                        // 预提取模式：值本身就是档序号，无需再查映射
                        if (preRq != int.MinValue) { t2.ReqdPrevOrd = preRq; t2.ReqdPrevS = preRq.ToString(); t2.ReqdPrevOrdS = t2.ReqdPrevS; }
                        if (preCu != int.MinValue) { t2.CurPrevOrd = preCu; t2.CurPrevS = preCu.ToString(); t2.CurPrevOrdS = t2.CurPrevS; }
                    } else {
                        if (rqS.Length > 0) {
                            if (o1 != int.MinValue) {
                            if (t2.ReqdPrevOrd != int.MinValue && o1 != t2.ReqdPrevOrd) {
                                t2.ReqdPrev2Ord = t2.ReqdPrevOrd;
                                // 事件进行中收到的变化属于下一次请求，结束后按当时的目标档开新事件
                                if (!t2.EvActive) { t2.PendToOrd = o1; t2.PendToRaw = rqS; }
                            }
                            t2.ReqdPrevOrd = o1; t2.ReqdPrevS = rqS; t2.ReqdPrevOrdS = o1.ToString();
                        }
                        }
                        if (cuS.Length > 0) {
                            if (o2 != int.MinValue) { t2.CurPrevOrd = o2; t2.CurPrevS = cuS; t2.CurPrevOrdS = o2.ToString(); }
                        }
                    }

                    // 初始对齐：刚上电时 目标档 == 当前档（不会一上来就换挡）
                    if (t2.ReqdPrevOrd != int.MinValue && t2.CurPrevOrd == int.MinValue) { t2.CurPrevOrd = t2.ReqdPrevOrd; t2.CurPrevOrdS = t2.ReqdPrevOrdS; }
                    else if (t2.CurPrevOrd != int.MinValue && t2.ReqdPrevOrd == int.MinValue) { t2.ReqdPrevOrd = t2.CurPrevOrd; t2.ReqdPrevOrdS = t2.CurPrevOrdS; }

                    if (trOrd < 20 && t2.ReqdPrevOrd != int.MinValue && t2.ReqdPrevOrd != t2.ReqdPrevOrdLast) {
                        trOrd++;
                        trace.Add("目标档序号变化 t=" + ts.ToString("0.###") + "  " + (t2.ReqdPrevOrdLast==int.MinValue?"(初值)":t2.ReqdPrevOrdLast.ToString()) + " -> " + t2.ReqdPrevOrd);
                        t2.ReqdPrevOrdLast = t2.ReqdPrevOrd;
                    }
                    // 链式起点档：只在第一次（还没开过事件）用当前档信号初始化
                    if (!t2.EvActive && t2.FromChainOrd == int.MinValue && t2.CurPrevOrd != int.MinValue) {
                        t2.FromChainOrd = t2.CurPrevOrd;
                        t2.FromChainRaw = t2.CurPrevS;   // 仅在最初用一次当前档信号
                    }
                    // 供分段记录显示
                    string rqOrdS = t2.ReqdPrevOrdS;
                    string cuOrdS = t2.CurPrevOrdS;

                    // ---- 状态分段（原始跳变，供「状态分段」sheet）----
                    if (stS.Length > 0) {
                        bool newSeg = (t2.StPrev.Length == 0) || (stS != t2.StPrev);
                        if (newSeg && trSeg < 15) {
                            trSeg++;
                            trace.Add("段开始 t=" + ts.ToString("0.###") + " 状态=" + stS + " 目标档序号=[" + rqOrdS + "] 当前档序号=[" + cuOrdS + "]");
                        }
                        if (t2.StPrev.Length == 0) {
                            t2.StPrev = stS; t2.StT0 = ts; t2.StSched = rqOrdS; t2.StCur = cuOrdS;
                        } else if (stS != t2.StPrev) {
                            segs[b].Add(new Seg35 { File = fileName, T0 = t2.StT0, T1 = ts, Val = t2.StPrev, Sched = t2.StSched, Cur = t2.StCur });
                            if (b == 0) { string sd = t2.StSched; if (sd == "") sd = "(空)"; if (!stSegDist.ContainsKey(sd)) stSegDist[sd] = 0; stSegDist[sd]++; }
                            t2.StPrev = stS; t2.StT0 = ts; t2.StSched = rqOrdS; t2.StCur = cuOrdS;
                        }
                    }

                    // ---- 换挡检测：目标档变化挂起 -> 状态开始变化即开启 -> 终止状态走完即结束 ----
                    if (stS.Length == 0) continue;   // 本行没有状态上报，跳过事件推进

                    if (!t2.EvActive) {
                        if (stS != "0") {
                            // 状态开始变化 => 正式开启事件
                            //   终点档 = 目标档变化带来的新值（PendToOrd）；
                            //   若没有挂起的目标变化（重试/异常），退回当前目标档
                            t2.EvActive = true;
                            t2.EvT0 = ts;
                            t2.EvEndTs = ts;
                            if (t2.PendToOrd != int.MinValue) {
                                t2.EvToOrd = t2.PendToOrd;
                                t2.EvToS = t2.PendToOrd.ToString();
                                t2.EvToRaw = t2.PendToRaw;
                            } else {
                                t2.EvToOrd = (t2.ReqdPrevOrd == int.MinValue) ? int.MinValue : t2.ReqdPrevOrd;
                                t2.EvToS = rqOrdS;
                                t2.EvToRaw = t2.ReqdPrevS;
                            }
                            t2.PendToOrd = int.MinValue; t2.PendToRaw = "";
                            // 起点档 = 链式当前档（初始化时来自当前档信号，之后来自上次事件的目标档）
                            t2.EvFromS = (t2.FromChainOrd != int.MinValue) ? t2.FromChainOrd.ToString()
                                       : ((cuOrdS != "") ? cuOrdS : rqOrdS);
                            t2.EvFromRaw = (t2.FromChainRaw != "") ? t2.FromChainRaw : t2.CurPrevS;
                            t2.EvPhases = new Dictionary<string,double>();
                            t2.EvSeq = new List<string>();
                            t2.EvZeroStart = 0.0;
                            t2.EvPhaseStart = ts;
                            t2.EvPhaseVal = stS;
                            t2.EvLastNonZero = ts;
                            t2.EvRaw = ln.Length > 200 ? ln.Substring(0, 200) : ln;
                        }
                    }

                    if (t2.EvActive) {
                        // 终止状态走完 => 换挡结束（不再依赖"状态回 0"）
                        //   目标=空档：终止状态 = 摘档(22/23)
                        //   目标=档位：终止状态 = 进档(12/13)
                        bool isTerminal;
                        if (t2.EvToOrd == 0) { isTerminal = (t2.EvPhaseVal == "22" || t2.EvPhaseVal == "23"); }
                        else { isTerminal = (t2.EvPhaseVal == "12" || t2.EvPhaseVal == "13"); }
                        if (isTerminal && stS != t2.EvPhaseVal && t2.EvPhases != null && t2.EvPhases.Count > 0) {
                            AddPhase(t2, t2.EvPhaseVal, ts - t2.EvPhaseStart);
                            evs[b].Add(new Ev35 {
                                File = fileName, T0 = t2.EvT0, T1 = ts,
                                FromG = int.MinValue, ToG = int.MinValue,
                                FromName = t2.EvFromS, ToName = t2.EvToS,
                                FromRaw = t2.EvFromRaw, ToRaw = t2.EvToRaw,
                                Done = true, SeqVals = t2.EvSeq, Phases = t2.EvPhases,
                                RawAtStart = (t2.EvRaw == null ? "" : t2.EvRaw)
                            });
                            // 事件结束：下一次的起点档 = 本次终点档（链式）
                            if (t2.EvToOrd != int.MinValue) { t2.FromChainOrd = t2.EvToOrd; }
                            t2.FromChainRaw = t2.EvToRaw;
                            t2.EvActive = false; t2.EvPhases = null; t2.EvSeq = null;
                            t2.EvZeroStart = 0.0; t2.EvLastPhaseVal = "";
                        }
                    }

                    if (t2.EvActive) {
                        if (stS != "0") {
                            // 从"无状态"恢复：这段空档时间补给【调速】阶段
                            if (t2.EvZeroStart > 0) {
                                double gapMs = ts - t2.EvZeroStart;
                                if (gapMs <= eventGap) {
                                    string spdVal = "";
                                    if (speedStates != null) {
                                        foreach (var sv in speedStates) { if (t2.EvPhases != null && t2.EvPhases.ContainsKey(sv)) { spdVal = sv; break; } }
                                        if (spdVal == "" && speedStates.Count > 0) spdVal = speedStates[0];
                                    }
                                    if (spdVal == "" || spdVal == "0") spdVal = t2.EvLastPhaseVal;
                                    if (spdVal != "" && spdVal != "0") { AddPhase(t2, spdVal, gapMs); if (trace.Count < 200) trace.Add("空档补时 t=" + ts.ToString("0.###") + " gap=" + (gapMs*1000).ToString("0.0") + "ms -> 阶段" + spdVal); }
                                }
                                t2.EvZeroStart = 0.0;
                            }
                            if (stS != t2.EvPhaseVal) {
                                AddPhase(t2, t2.EvPhaseVal, ts - t2.EvPhaseStart);
                                t2.EvPhaseVal = stS;
                                t2.EvPhaseStart = ts;
                            }
                            t2.EvLastNonZero = ts;
                        } else {
                            // 回到 0：先结算当前阶段，记住是哪个阶段，供"空档补时"使用
                            if (t2.EvPhaseVal != "" && t2.EvPhaseVal != "0") {
                                AddPhase(t2, t2.EvPhaseVal, ts - t2.EvPhaseStart);
                                t2.EvLastPhaseVal = t2.EvPhaseVal;
                                t2.EvPhaseVal = "0";
                                t2.EvPhaseStart = ts;
                            }
                            if (t2.EvZeroStart == 0.0) { t2.EvZeroStart = ts; t2.EvEndTs = ts; }
                            if ((ts - t2.EvZeroStart) > eventGap) {
                                if (t2.EvPhases.Count > 0) {
                                    evs[b].Add(new Ev35 {
                                        File = fileName, T0 = t2.EvT0, T1 = t2.EvEndTs,
                                        FromG = int.MinValue, ToG = int.MinValue,
                                        FromName = t2.EvFromS, ToName = t2.EvToS,
                                        FromRaw = t2.EvFromRaw, ToRaw = t2.EvToRaw,
                                        Done = true, SeqVals = t2.EvSeq, Phases = t2.EvPhases,
                                        RawAtStart = (t2.EvRaw == null ? "" : t2.EvRaw)
                                    });
                                }
                                if (trace.Count < 200) {
                                    var pb = new StringBuilder();
                                    if (t2.EvPhases != null) foreach (var kv in t2.EvPhases) pb.Append(kv.Key).Append("=").Append((kv.Value*1000).ToString("0.0")).Append("ms ");
                                    trace.Add("事件关闭 T0=" + t2.EvT0.ToString("0.###") + " T1=" + t2.EvEndTs.ToString("0.###") + " 阶段: " + pb.ToString());
                                }
                                // 事件结束：下一次的起点档 = 本次终点档（链式）
                                if (t2.EvToOrd != int.MinValue) { t2.FromChainOrd = t2.EvToOrd; }
                                t2.FromChainRaw = t2.EvToRaw;
                                t2.EvActive = false;
                                t2.EvPhases = null; t2.EvSeq = null;
                                t2.EvZeroStart = 0.0; t2.EvLastPhaseVal = "";
                            }
                        }
                    }
                }
            }
        }

        if (runRqCnt > 0) { if (!rqDist.ContainsKey(runRqVal)) rqDist[runRqVal] = 0; rqDist[runRqVal] += runRqCnt; }
        if (runCuCnt > 0) { if (!cuDist.ContainsKey(runCuVal)) cuDist[runCuVal] = 0; cuDist[runCuVal] += runCuCnt; }
        // 文件收尾
        for (int b = 0; b < 2; b++) {
            var t2 = sides[b];
            if (t2.EvActive && t2.EvPhases != null && t2.EvPhases.Count > 0) {
                if (t2.EvPhaseVal != "" && t2.EvPhaseVal != "0")
                    AddPhase(t2, t2.EvPhaseVal, tLast - t2.EvPhaseStart);
                evs[b].Add(new Ev35 {
                    File = fileName, T0 = t2.EvT0, T1 = (t2.EvEndTs > 0 ? t2.EvEndTs : tLast),
                    FromG = int.MinValue, ToG = int.MinValue,
                    FromName = t2.EvFromS, ToName = t2.EvToS,
                    FromRaw = t2.EvFromRaw, ToRaw = t2.EvToRaw,
                    Done = false, SeqVals = t2.EvSeq, Phases = t2.EvPhases
                });
                t2.EvActive = false;
            }
            if (t2.StActive) t2.StCount++;
            if (t2.StPrev.Length > 0) {
                segs[b].Add(new Seg35 { File = fileName, T0 = t2.StT0, T1 = tLast, Val = t2.StPrev, Sched = t2.StSched, Cur = t2.StCur });
                if (b == 0) { string sd2 = t2.StSched; if (sd2 == "") sd2 = "(空)"; if (!stSegDist.ContainsKey(sd2)) stSegDist[sd2] = 0; stSegDist[sd2]++; }
            }
            _stCount[b] = t2.StCount;
        if (b == 0) {
            trace.Add("=== 第7列分阶段检测 ===");
            trace.Add("① 原始单元格   非空=" + st1Raw + "  非零=" + st1Nz);
            trace.Add("② Canon 之后   非空=" + st2Can + "  非零=" + st2Nz);
            trace.Add("③ 映射档序号   成功=" + st3Ord + "（其中0档=" + st3Zero + "）  未定义=" + st3Undef);
            trace.Add("④ 沿用后非零次数=" + st4PrevNz);
            var sdk = new List<string>();
            foreach (var kv in stSegDist) sdk.Add(kv.Key + "×" + kv.Value);
            trace.Add("⑤ 分段Sched分布 " + string.Join("  ", sdk.ToArray()));

            // ---- 断言：每一步都必须符合预期 ----
            asserts.Add(new As35("A1 文件可读且非空", nRows > 0, "数据行=" + nRows));
            asserts.Add(new As35("A2 每行字段数>=列数", shortRows == 0, "字段不足行=" + shortRows + "/" + nRows + " 表头列数=" + colCount));
            asserts.Add(new As35("A3 第7列读到非空值", st1Raw > 0, "非空=" + st1Raw));
            asserts.Add(new As35("A4 第7列存在非零值", st1Nz > 0, "非零=" + st1Nz + "（全0说明该列被清零）"));
            asserts.Add(new As35("A5 Canon 未丢失数据", st2Can == st1Raw, "原始=" + st1Raw + " Canon后=" + st2Can));
            asserts.Add(new As35("A6 第7列能映射成档序号", st3Ord > 0, "成功=" + st3Ord + " 未定义=" + st3Undef));
            asserts.Add(new As35("A7 沿用后仍保留非零档位", st4PrevNz > 0, "非零次数=" + st4PrevNz));
            bool segConst = (stSegDist.Count <= 1);
            asserts.Add(new As35("A8 分段目标档非常数", !segConst, "取值种类=" + stSegDist.Count + " " + string.Join(" ", sdk.ToArray())));
            asserts.Add(new As35("A9 第8列(对照)读到值", rawCuM > 0, "当前档样本=" + rawCuM));
            // A13 每个事件：时长 == 各阶段之和
            int badDur = 0; string badEx = "";
            foreach (var evx in evM) {
                double sum = 0; foreach (var pv in evx.Phases.Values) sum += pv;
                double dur = (evx.T1 - evx.T0);
                if (Math.Abs(sum - dur) * 1000.0 > 2.0) {
                    badDur++;
                    if (badEx == "") badEx = "例: T0=" + evx.T0.ToString("0.###") + " T1=" + evx.T1.ToString("0.###") + " 时长=" + (dur*1000).ToString("0.0") + "ms 阶段和=" + (sum*1000).ToString("0.0") + "ms";
                }
            }
            asserts.Add(new As35("A13 事件时长=各阶段之和", badDur == 0, "不一致事件=" + badDur + "/" + evM.Count + (badEx == "" ? "" : "  " + badEx)));
            // 主循环 vs 独立扫描（两次独立读取必须一致）
            try {
                var scs = ScanCols(path, enc, skipLines, delim, cRqM, cCuM);
                var sc7 = scs[0];
                var sc8 = scs[1];
                asserts.Add(new As35("A10 第7列: 主循环=独立扫描", st1Raw == sc7[0],
                    "主循环非空=" + st1Raw + " 独立扫描非空=" + sc7[0] + "（非零=" + sc7[1] + " 取值种类=" + sc7[2] + "）"));
                asserts.Add(new As35("A11 第8列: 主循环=独立扫描", rawCuM == sc8[0],
                    "主循环=" + rawCuM + " 独立扫描=" + sc8[0]));
                asserts.Add(new As35("A12 独立扫描: 第7列有非零值", sc7[1] > 0,
                    "非零=" + sc7[1] + " 取值种类=" + sc7[2]));
            } catch (Exception ex3) {
                asserts.Add(new As35("A10 独立扫描", false, "异常: " + ex3.Message));
            }
        }

        }
    }
    public static int[] _stCount = new int[2];
}
'@
    Add-Type -TypeDefinition $coreSrc -Language CSharp -ErrorAction Stop
    $script:CoreOk = $true
} catch {
    Write-Log ('C# 解析内核编译失败，退回 PowerShell 解析: ' + $_.Exception.Message) 'WARN'
}


trap {
    $ex = $_.Exception
    Write-Log ('未捕获异常 ' + $ex.GetType().FullName + ' : ' + $ex.Message) 'FATAL'
    try { Write-Log ('位置: ' + $_.InvocationInfo.PositionMessage) 'FATAL' } catch { }
    Write-Host ''
    Write-Host ('[致命错误] ' + $ex.Message) -ForegroundColor Red
    exit 99
}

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

$script:XmlBadChars = [char[]](@(0..8) + @(11,12) + @(14..31) + @(34,38,60,62))
function Esc-Xml {
    param([string]$S)
    if ($null -eq $S) { return '' }
    if ($S.IndexOfAny($script:XmlBadChars) -lt 0) { return $S }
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
    $cols = New-Object string[] 64
    for ($ci = 0; $ci -lt 64; $ci++) { $cols[$ci] = Get-ColName ($ci + 1) }
    return @{ W = $w; St = $st; Row = 0; SB = (New-Object System.Text.StringBuilder 4096); Cols = $cols }
}

function Add-SheetRow {
    param($Sheet, [object[]]$Values, [bool]$Bold)
    $Sheet.Row++
    $r = $Sheet.Row
    $sb = $Sheet.SB
    $cols = $Sheet.Cols
    if ($Values.Length -gt $cols.Length) {
        $newCols = New-Object string[] $Values.Length
        for ($ci = 0; $ci -lt $newCols.Length; $ci++) { $newCols[$ci] = Get-ColName ($ci + 1) }
        $Sheet.Cols = $newCols; $cols = $newCols
    }
    [void]$sb.Append('<row r="').Append($r).Append('">')
    $styleAttr = ''
    if ($Bold) { $styleAttr = ' s="1"' }
    for ($i = 0; $i -lt $Values.Length; $i++) {
        $ref = $cols[$i] + $r
        $v = $Values[$i]
        if ($null -eq $v) {
            [void]$sb.Append('<c r="').Append($ref).Append('"').Append($styleAttr).Append('/>')
        } elseif ($v -is [double] -or $v -is [int] -or $v -is [long] -or $v -is [decimal]) {
            $num = ([double]$v).ToString('R', [System.Globalization.CultureInfo]::InvariantCulture)
            [void]$sb.Append('<c r="').Append($ref).Append('"').Append($styleAttr).Append('><v>').Append($num).Append('</v></c>')
        } else {
            $txt = [string]$v
            if ($txt.IndexOfAny($script:XmlBadChars) -ge 0) { $txt = Esc-Xml $txt }
            [void]$sb.Append('<c r="').Append($ref).Append('" t="inlineStr"').Append($styleAttr).Append('><is><t xml:space="preserve">').Append($txt).Append('</t></is></c>')
        }
    }
    [void]$sb.Append('</row>')
    if ($sb.Length -ge 65536) { $Sheet.W.Write($sb.ToString()); [void]$sb.Clear() }
}

function Close-SheetXml {
    param($Sheet)
    if ($Sheet.SB.Length -gt 0) { $Sheet.W.Write($Sheet.SB.ToString()); [void]$Sheet.SB.Clear() }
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


# ============================ 值归一化 ============================
#  同一含义的不同写法统一成一个十进制整数键：
#    "245" / "245.0" / "0xF5" / "0xf5"  ->  "245"
#    "-1"  / "-1.0"                     ->  "-1"
#  这样 config.txt 里写 0xF5 还是 245 都行，数据里是十六进制还是十进制也都行。
function Get-ValKey {
    param([string]$S)
    if ($null -eq $S) { return '' }
    $t = $S.Trim().Trim('"').Trim()
    if ($t -eq '') { return '' }
    $neg = $false
    if ($t.StartsWith('-')) { $neg = $true; $t = $t.Substring(1) }
    elseif ($t.StartsWith('+')) { $t = $t.Substring(1) }
    if ($t -match '^0[xX][0-9A-Fa-f]+$') {
        try {
            $v = [long]::Parse($t.Substring(2), [System.Globalization.NumberStyles]::HexNumber, $inv)
            if ($neg) { $v = -$v }
            return $v.ToString()
        } catch { return '' }
    }
    $d = 0.0
    if ([double]::TryParse($t, [System.Globalization.NumberStyles]::Float, $inv, [ref]$d)) {
        if ($neg) { $d = -$d }
        return ([long]$d).ToString()
    }
    return ''
}

# ============================ 配置 ============================
#  纯文本 键 = 值；写错只影响那一行；文件缺失用内置默认值
$Cfg = @{
    EventGap    = 0.5
    StatePad    = 0.2
    MinShiftMs  = 30
    MinPhaseMs  = 20
    ColTime     = 'Time'
    ColStateM   = 'TCU1_GSEQva_e_GearShiftStat'
    ColStateR   = 'TCU2_GSEQva_e_GearShiftStat,TCU2_GSEQ'
    ColReqdM    = 'TC1_T1_TrsmReqdGr,TCU1_T1_TrsmReqdGr'
    ColReqdR    = 'TC1_T2_TrsmReqdGr,TCU1_T2_TrsmReqdGr,TC2_T2_TrsmReqdGr,TCU2_T2_TrsmReqdGr'
    ColCurrM    = 'ETC2_T1_TrsmCurrGr'
    ColCurrR    = 'ETC2_T2_TrsmCurrGr,ETC2_TCU2_T2_TrsmCurrGr'
    CurrMap     = @{ '-1' = 1; '0' = 0; '1' = 1; '2' = 2 }   # 键统一为十进制整数文本
    # 两套编码都兼容：实测(0/120/119/98) + DBC VTAB(125/223/245/244)
    ReqdMap     = @{ '0' = 0; '120' = 1; '119' = 2; '98' = 1; '125' = 0; '223' = 1; '245' = 1; '244' = 2 }
    NameMap     = @{ '98' = '1档(倒)'; '-1' = '1档(倒)' }
}

# 只读前 64KB 判断编码，返回编码对象（配合流式读取，避免整文件进内存）
function Get-EncInfo {
    param([string]$Path)
    $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
    try {
        $buf = New-Object 'byte[]' 65536
        $n = $fs.Read($buf, 0, 65536)
    } finally { $fs.Close() }
    $enc = $utf8NoBom; $name = 'UTF-8'
    if ($n -ge 3 -and $buf[0] -eq 0xEF -and $buf[1] -eq 0xBB -and $buf[2] -eq 0xBF) { $enc = $utf8Bom }
    elseif ($n -ge 2 -and $buf[0] -eq 0xFF -and $buf[1] -eq 0xFE) { $enc = [System.Text.Encoding]::Unicode; $name = 'UTF-16LE' }
    else {
        $isUtf8 = $true
        try { $null = (New-Object System.Text.UTF8Encoding -ArgumentList $false, $true).GetString($buf, 0, $n) } catch { $isUtf8 = $false }
        if (-not $isUtf8) { try { $enc = [System.Text.Encoding]::GetEncoding(936); $name = 'GBK' } catch { } }
    }
    return @{ Enc = $name; EncObj = $enc }
}

function Read-AllLinesAuto {
    param([string]$Path)
    $bytes = [System.IO.File]::ReadAllBytes($Path)
    $enc = $utf8NoBom
    $encName = 'UTF-8'
    if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) {
        $enc = $utf8Bom
    }
    elseif ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFF -and $bytes[1] -eq 0xFE) {
        $enc = [System.Text.Encoding]::Unicode; $encName = 'UTF-16LE'
    }
    else {
        $isUtf8 = $true
        try { $null = (New-Object System.Text.UTF8Encoding -ArgumentList $false, $true).GetString($bytes) } catch { $isUtf8 = $false }
        if (-not $isUtf8) {
            try { $enc = [System.Text.Encoding]::GetEncoding(936); $encName = 'GBK' } catch { }
        }
    }
    $text = $enc.GetString($bytes)
    return @{ Lines = @($text -split "`r?`n"); Enc = $encName }
}

$cfgPath = $ConfigFile
if ($cfgPath -eq '') { $cfgPath = Join-Path $PSScriptRoot 'config.txt' }
if (Test-Path -LiteralPath $cfgPath) {
    $cfgRead = Read-AllLinesAuto $cfgPath
    $badCfg = 0
    $ln = 0
    foreach ($raw in $cfgRead.Lines) {
        $ln++
        $line = $raw.Trim()
        if ($line -eq '' -or $line.StartsWith('#')) { continue }
        $eq = $line.IndexOf('=')
        if ($eq -lt 1) { $badCfg++; continue }
        $key = $line.Substring(0, $eq).Trim()
        $val = $line.Substring($eq + 1).Trim()
        $hpos = $val.IndexOf('#')
        if ($hpos -ge 0) { $val = $val.Substring(0, $hpos).Trim() }
        if ($key.StartsWith('CurrMap.')) {
            $n1 = 0
            $k1 = Get-ValKey $key.Substring(8)
            if ($k1 -ne '' -and [int]::TryParse($val, [ref]$n1)) { $Cfg.CurrMap[$k1] = $n1 } else { $badCfg++ }
        }
        elseif ($key.StartsWith('ReqdMap.')) {
            $n2 = 0
            $k2 = Get-ValKey $key.Substring(8)
            if ($k2 -ne '' -and [int]::TryParse($val, [ref]$n2)) { $Cfg.ReqdMap[$k2] = $n2 } else { $badCfg++ }
        }
        elseif ($key -match '^(EventGap|StatePad|MinShiftMs|MinPhaseMs)$') {
            $d1 = 0.0
            if ([double]::TryParse($val, [System.Globalization.NumberStyles]::Float, $inv, [ref]$d1)) { $Cfg[$key] = $d1 } else { $badCfg++ }
        }
        elseif ($key.StartsWith('Name.')) {
            $k3 = Get-ValKey $key.Substring(5)
            if ($k3 -ne '') { $Cfg.NameMap[$k3] = $val } else { $badCfg++ }
        }
        elseif ($key -match '^Col[A-Za-z]+$') { $Cfg[$key] = $val }
        else { $badCfg++ }
    }
    $cfgNote = '已加载配置: ' + $cfgPath + '  (问题行 ' + $badCfg + ' 处)'
}
else {
    $cfgNote = '未找到 config.txt，使用内置默认值'
}

# 命令行覆盖
if ($EventGap -ge 0) { $Cfg.EventGap = $EventGap }
if ($MinShiftMs -ge 0) { $Cfg.MinShiftMs = $MinShiftMs }

# ============================ 断言 ============================
# 参数/配置不符合预期立即抛异常（由 INIT 阶段捕获并写日志）
function Assert-Config {
    if ([double]$Cfg.EventGap -lt 0)   { throw ('EventGap 不能为负: ' + $Cfg.EventGap) }
    if ([double]$Cfg.StatePad -lt 0)   { throw ('StatePad 不能为负: ' + $Cfg.StatePad) }
    if ([double]$Cfg.StatePad -gt 5)   { throw ('StatePad 过大(>5s)，请检查: ' + $Cfg.StatePad) }
    if ([double]$Cfg.MinShiftMs -lt 0) { throw ('MinShiftMs 不能为负: ' + $Cfg.MinShiftMs) }
    if ([double]$Cfg.MinPhaseMs -lt 0) { throw ('MinPhaseMs 不能为负: ' + $Cfg.MinPhaseMs) }

    if ($null -eq $Cfg.CurrMap -or $Cfg.CurrMap.Count -eq 0) { throw 'CurrMap 为空，当前档无法解析' }
    if ($null -eq $Cfg.ReqdMap -or $Cfg.ReqdMap.Count -eq 0) { throw 'ReqdMap 为空，目标档无法解析' }

    foreach ($k in $Cfg.CurrMap.Keys) {
        $v = $Cfg.CurrMap[$k]
        if ($null -eq (Get-ValKey ([string]$k))) { throw ('CurrMap 键无法归一化: ' + $k) }
        if ([int]$v -lt 0 -or [int]$v -gt 9) { throw ('CurrMap.' + $k + ' 档序号异常: ' + $v) }
    }
    foreach ($k in $Cfg.ReqdMap.Keys) {
        $v = $Cfg.ReqdMap[$k]
        if ($null -eq (Get-ValKey ([string]$k))) { throw ('ReqdMap 键无法归一化: ' + $k) }
        if ([int]$v -lt 0 -or [int]$v -gt 9) { throw ('ReqdMap.' + $k + ' 档序号异常: ' + $v) }
    }
    foreach ($cn in @('ColTime','ColStateM','ColStateR','ColReqdM','ColReqdR','ColCurrM','ColCurrR')) {
        if ([string]::IsNullOrWhiteSpace([string]$Cfg[$cn])) { throw ('列名关键字为空: ' + $cn) }
    }
}

# ============================ 值映射（value_map.csv） ============================
$PHASE_CODE = @{ '无换挡' = 0; '降扭' = 1; '摘档' = 2; '调速' = 3; '进档' = 4; '忽略' = 0; '其他' = 0; '未知' = -1 }
$PHASE_NAME = @{ 0 = '无换挡'; 1 = '降扭'; 2 = '摘档'; 3 = '调速'; 4 = '进档' }

$confFile = $ValueMapFile
if ($confFile -eq '') { $confFile = Join-Path $PSScriptRoot 'value_map.csv' }
if (-not (Test-Path -LiteralPath $confFile)) {
    Fail ('找不到值映射表: ' + $confFile + [char]10 + '  表头必须是: 信号名,值,中文含义,DBC枚举名,阶段,是否失败')
}

$confGroups = @{}
try {
    foreach ($r in (Import-Csv -LiteralPath $confFile -Encoding UTF8)) {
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
            Cn = ([string]$r.'中文含义'); Dbc = ([string]$r.'DBC枚举名'); Phase = $ph; Fail = $fail
        }
    }
}
catch { Fail ('value_map.csv 解析失败: ' + $_.Exception.Message) }

if ($confGroups.Count -eq 0) { Fail ('value_map.csv 里没有任何有效数据行: ' + $confFile) }

$script:StateCn = @{}
$script:PhaseOf = @{}
$script:FailSet = @{}
$script:SigCache = @{}
$script:PhaseByName = @{}
$script:CurrText = @{}
$script:ReqdText = @{}
$script:GearLabelMemo = @{}
$script:StateTextMemo = @{}

function Get-SigGroup {
    param([string]$SigName)
    if ($script:SigCache.ContainsKey($SigName)) { return $script:SigCache[$SigName] }
    $g = $null
    if ($confGroups.ContainsKey($SigName)) { $g = $confGroups[$SigName] }
    else {
        foreach ($ck in $confGroups.Keys) {
            if ($SigName.IndexOf($ck, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) { $g = $confGroups[$ck]; break }
        }
    }
    $script:SigCache[$SigName] = $g
    return $g
}

function Initialize-StateMaps {
    param([string]$SigName)
    $g = Get-SigGroup $SigName
    if ($null -eq $g) { return $false }
    foreach ($vk in $g.Keys) {
        $script:StateCn[$vk] = [string]$g[$vk].Cn
        $script:PhaseOf[$vk] = [int]$g[$vk].Phase
        $script:PhaseByName[[string]$g[$vk].Cn] = [int]$g[$vk].Phase
        if ([int]$g[$vk].Fail -eq 1) { $script:FailSet[$vk] = 1 }
    }
    return $true
}

function Initialize-GearTextMaps {
    param([string]$CurrSig, [string]$ReqdSig)
    $gc = Get-SigGroup $CurrSig
    if ($null -ne $gc) {
        foreach ($vk in $gc.Keys) {
            $cn = [string]$gc[$vk].Cn
            $db = [string]$gc[$vk].Dbc
            if ($cn -ne '') { $script:CurrText[$cn] = $vk }
            if ($db -ne '') { $script:CurrText[$db] = $vk }
        }
    }
    $gr = Get-SigGroup $ReqdSig
    if ($null -ne $gr) {
        foreach ($vk in $gr.Keys) {
            $cn = [string]$gr[$vk].Cn
            $db = [string]$gr[$vk].Dbc
            if ($cn -ne '') { $script:ReqdText[$cn] = $vk }
            if ($db -ne '') { $script:ReqdText[$db] = $vk }
        }
    }
}

# ---- 初始化状态映射（必须在解析前执行）----
$okM = Initialize-StateMaps $Cfg.ColStateM
$okR = Initialize-StateMaps $Cfg.ColStateR
Initialize-GearTextMaps $Cfg.ColCurrM $Cfg.ReqdM
if (-not $okM -and -not $okR) {
    Fail ('value_map.csv 里找不到状态信号的映射: ' + $Cfg.ColStateM + ' / ' + $Cfg.ColStateR)
}
$phCnt = 0
foreach ($vk in $script:PhaseOf.Keys) { if ([int]$script:PhaseOf[$vk] -ge 0) { $phCnt++ } }
$stateNote = '状态映射: ' + $script:StateCn.Count + ' 个值，其中 ' + $phCnt + ' 个有阶段归属，失败值 ' + $script:FailSet.Count + ' 个'

# ============================ 小工具 ============================
function Get-ValText {
    param([double]$V)
    if ($V -eq [math]::Floor($V) -and [math]::Abs($V) -lt 1e15) { return ([long]$V).ToString() }
    return $V.ToString('0.######', $inv)
}

function Get-HexText {
    param([double]$V)
    if ($V -eq [math]::Floor($V) -and $V -ge 0 -and $V -le 0xFFFFFF) { return ('0x' + ([long]$V).ToString('X2')) }
    if ($V -eq [math]::Floor($V) -and $V -lt 0) { return ('-' + ('0x' + ([long](-$V)).ToString('X2'))) }
    return ''
}

function Get-GearName {
    param([int]$G)
    if ($G -eq 0) { return '空档' }
    if ($G -eq -1) { return '倒档' }
    if ($G -ge 1 -and $G -le 9) { return ([string]$G + '档') }
    return ('档' + [string]$G)
}

function Get-GearNo {
    param([string]$V, [string]$Kind)
    if ($null -eq $V) { return $UNSET }
    $t = $V.Trim().Trim('"').Trim()
    if ($t -eq '') { return $UNSET }

    $k = Get-ValKey $t
    if ($k -ne '') {
        if ($Kind -eq 'Curr') {
            if ($Cfg.CurrMap.ContainsKey($k)) { return [int]$Cfg.CurrMap[$k] }
        }
        else {
            if ($Cfg.ReqdMap.ContainsKey($k)) { return [int]$Cfg.ReqdMap[$k] }
        }
    }
    # 文本兜底：导出成符号名（如 Neutral / D-1 / 1档）时，按 value_map 里的含义反查
    if ($Kind -eq 'Curr') {
        if ($script:CurrText.ContainsKey($t)) {
            $rk = [string]$script:CurrText[$t]
            if ($Cfg.CurrMap.ContainsKey($rk)) { return [int]$Cfg.CurrMap[$rk] }
        }
    }
    else {
        if ($script:ReqdText.ContainsKey($t)) {
            $rk = [string]$script:ReqdText[$t]
            if ($Cfg.ReqdMap.ContainsKey($rk)) { return [int]$Cfg.ReqdMap[$rk] }
        }
    }
    return $UNSET
}

function Get-GearLabel {
    param([string]$V, [string]$Kind)
    if ([string]::IsNullOrWhiteSpace($V)) { return '' }
    $mk = $Kind + '|' + $V
    if ($script:GearLabelMemo.ContainsKey($mk)) { return $script:GearLabelMemo[$mk] }
    $res = ''
    if ($Kind -eq 'Ord') {
        $oi = 0
        if ([int]::TryParse($V, [ref]$oi)) { $res = Get-GearName $oi }
    } else {
        $t = Get-CanonVal $V
        $k = Get-ValKey $t
        if ($k -ne '' -and $Cfg.NameMap.ContainsKey($k)) { $res = [string]$Cfg.NameMap[$k] }
        else {
            $n = Get-GearNo $t $Kind
            if ($n -ne $UNSET) { $res = Get-GearName $n }
        }
    }
    $script:GearLabelMemo[$mk] = $res
    return $res
}

function Get-PairLabel {
    param($Ev)
    $a = [string]$Ev.FromName
    $b = [string]$Ev.ToName
    if ($a -eq '') { $a = Get-GearName ([int]$Ev.FromG) }
    if ($b -eq '') { $b = Get-GearName ([int]$Ev.ToG) }
    return ($a + '→' + $b)
}

# 规范值：0x78 / 120 / 120.000000 统一成 "120"；非数值原样
function Get-CanonVal {
    param([string]$V)
    if ([string]::IsNullOrEmpty($V)) { return '' }
    $k = Get-ValKey $V
    if ($k -ne '') { return $k }
    return $V.Trim().Trim('"').Trim()
}

function Get-StateText {
    param([string]$V)
    $mk = [string]$V
    if ($script:StateTextMemo.ContainsKey($mk)) { return $script:StateTextMemo[$mk] }
    if ($V -ne '') { $nk = Get-ValKey $V; if ($nk -ne '') { $V = $nk } }
    if ($script:StateCn.ContainsKey($V)) { $r = [string]$script:StateCn[$V] }
    else { $r = ('未知(' + $V + ')') }
    $script:StateTextMemo[$mk] = $r
    return $r
}

function Get-PhaseOf {
    param([string]$V)
    if ($script:PhaseOf.ContainsKey($V)) { return [int]$script:PhaseOf[$V] }
    return -1
}

# 副本质检：抽查前 2 万行，返回第 7/8 列的非空数与"非零"数
function Test-CopyColumns {
    param([string]$Path, [int]$Col7 = 6, [int]$Col8 = 7)
    $r = @{ C7 = 0; C7NonZero = 0; C8 = 0; Rows = 0 }
    try {
        $sr = New-Object System.IO.StreamReader($Path, [System.Text.Encoding]::UTF8, $true, 1048576)
        try {
            [void]$sr.ReadLine()
            $n = 0
            while (-not $sr.EndOfStream -and $n -lt 20000) {
                $l = $sr.ReadLine(); if ($l.Length -eq 0) { continue }
                $n++
                $t = $l.Split(',')
                if ($t.Length -gt $Col7) {
                    $v = $t[$Col7].Trim()
                    if ($v -ne '') { $r.C7++; if ($v -notmatch '^[-+]?0+(\.0*)?$') { $r.C7NonZero++ } }
                }
                if ($t.Length -gt $Col8 -and $t[$Col8].Trim() -ne '') { $r.C8++ }
            }
            $r.Rows = $n
        } finally { $sr.Close() }
    } catch { }
    return $r
}

# 操作前检测：报告当前副本里目标档列是否全为 0 / 是否为空
function Show-CopyState {
    param([string]$Path, [string]$Tag, [int]$Col7 = 6, [int]$Col8 = 7)
    if (-not (Test-Path -LiteralPath $Path)) {
        Write-Log ('  [' + $Tag + '] 副本不存在: ' + (Split-Path -Leaf $Path))
        return 'missing'
    }
    $q = Test-CopyColumns -Path $Path -Col7 $Col7 -Col8 $Col8
    $state = if ($q.C7 -eq 0) { '全空' } elseif ($q.C7NonZero -eq 0) { '全0' } else { '正常' }
    Write-Log ('  [' + $Tag + '] 目标档列非空=' + $q.C7 + '（非零=' + $q.C7NonZero + '）  当前档列非空=' + $q.C8 + '  => ' + $state)
    return $state
}

# ============================ 明文探测 / Excel 转写 ============================
function Test-IsPlainText {
    param([string]$Path)
    $fs = $null
    try {
        $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        $buf = New-Object 'byte[]' 4096
        $n = $fs.Read($buf, 0, 4096)
        $fs.Close()
        $fs = $null
        if ($n -le 100) { return $true }
        $ok = 0
        $hasSep = $false      # 任意一种分隔符（逗号/制表/分号/竖线）
        for ($i = 0; $i -lt $n; $i++) {
            $b = $buf[$i]
            if (($b -ge 32 -and $b -le 126) -or $b -eq 9 -or $b -eq 10 -or $b -eq 13 -or $b -ge 128) { $ok++ }
            if ($b -eq 44 -or $b -eq 9 -or $b -eq 59 -or $b -eq 124) { $hasSep = $true }
        }
        $ratio = $ok * 100.0 / [math]::Max($n, 1)
        if ($ratio -ge 90.0 -and $hasSep) { return $true }
        return $false
    }
    catch {
        if ($null -ne $fs) { try { $fs.Close() } catch { } }
        return $false
    }
}

function Invoke-ExcelTranscribe {
    param([string]$InPath, [string]$OutPath)

    $vbaCode = @'
Option Explicit

Public Function Ping() As String
    Ping = "pong"
End Function

Public Function CopyPlain(ByVal sArg As String) As String
    ' 二进制原样拷贝：不解码、不转码、不切行，保证与源文件逐字节一致
    Dim p As Long, sIn As String, sOut As String
    Dim st As Object, st2 As Object, buf As Variant, nBytes As Double
    On Error GoTo EH
    p = InStr(1, sArg, "|")
    If p = 0 Then
        CopyPlain = "ERR badarg"
        Exit Function
    End If
    sIn = Left$(sArg, p - 1)
    sOut = Mid$(sArg, p + 1)

    Set st = CreateObject("ADODB.Stream")
    st.Type = 1
    st.Open
    st.LoadFromFile sIn

    Set st2 = CreateObject("ADODB.Stream")
    st2.Type = 1
    st2.Open

    nBytes = 0
    Do While Not st.EOS
        buf = st.Read(65536)
        If LenB(buf) = 0 Then Exit Do
        st2.Write buf
        nBytes = nBytes + LenB(buf)
    Loop
    st2.SaveToFile sOut, 2
    st2.Close
    st.Close
    Set st = Nothing
    Set st2 = Nothing

    CopyPlain = "OK bytes=" & Format$(nBytes, "0")
    Exit Function
EH:
    On Error Resume Next
    If Not st Is Nothing Then st.Close
    If Not st2 Is Nothing Then st2.Close
    Set st = Nothing
    Set st2 = Nothing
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

        $ping = $null
        try { $ping = [string]$xl.Run('SigStats.Ping') } catch {
            try {
                $t = $xl.GetType()
                $ping = [string]$t.InvokeMember('Run', [System.Reflection.BindingFlags]::InvokeMethod, $null, $xl, @('SigStats.Ping'))
            } catch { Fail ('宏无法运行：' + $_.Exception.Message + '。若提示 macro may not be available，说明宏被安全策略禁用，需在信任中心启用宏。') }
        }
        if ($ping -ne 'pong') { Fail ('宏运行异常，返回: ' + $ping) }

        if (Test-Path -LiteralPath $OutPath) { Remove-Item -LiteralPath $OutPath -Force -ErrorAction SilentlyContinue }

        Write-Prog 'Excel 转写中（10~60 秒，请勿关闭 Excel）...'
        $res = ''
        try { $res = [string]$xl.Run('SigStats.CopyPlain', ($InPath + '|' + $OutPath)) }
        catch {
            try {
                $t = $xl.GetType()
                $res = [string]$t.InvokeMember('Run', [System.Reflection.BindingFlags]::InvokeMethod, $null, $xl, @('SigStats.CopyPlain', ($InPath + '|' + $OutPath)))
            } catch { Fail ('调用 VBA 转写失败：' + $_.Exception.Message) }
        }

        if ($res -notmatch '^OK') {
            $hint = ''
            if ($res -match '^ERR 0') {
                $hint = '  —— ERR 0 通常是：① Excel 里开着同名文件  ② 上次运行的 EXCEL.EXE 残留（任务管理器结束它）  ③ 输出目录不可写'
            }
            Fail ('VBA 转写失败: ' + $res + $hint)
        }
        if (-not (Test-Path -LiteralPath $OutPath)) { Fail ('转写后没有生成明文文件: ' + $OutPath) }

        $plainInfo = New-Object System.IO.FileInfo -ArgumentList $OutPath
        if ($res -match 'bytes=([0-9]+)') {
            $nBytes = [double]$Matches[1]
            $delta = [math]::Abs([double]$plainInfo.Length - $nBytes)
            if ($delta -gt 64) { Fail ('转写大小不一致（应 ' + $nBytes + ' 字节，实际 ' + $plainInfo.Length + '），可能截断') }
        }
        if (-not (Test-IsPlainText $OutPath)) { Fail ('转写出来的仍是密文: ' + $OutPath) }

        Write-Log ('  转写完成: ' + $plainInfo.Length + ' bytes')
    }
    finally {
        try { if ($null -ne $wb) { $wb.Close($false) } } catch { }
        try { if ($null -ne $xl) { $xl.Quit() } } catch { }
        try { if ($null -ne $xl) { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($xl) } } catch { }
        [System.GC]::Collect()
        [System.GC]::WaitForPendingFinalizers()
        $xl = $null
        $wb = $null
    }
    Write-ProgDone
    # 确认 Excel 已退出（没退干净会锁住文件，影响下一次运行）
    try {
        Start-Sleep -Milliseconds 300
        $left = @(Get-Process -Name EXCEL -ErrorAction SilentlyContinue)
        if ($left.Count -gt 0) { Write-Log ('  ! 转写后仍有 ' + $left.Count + ' 个 EXCEL.EXE 未退出，建议加 -KillExcel 重跑') 'WARN' }
    } catch { }
}

# ============================================================================
#  一、初始化
# ============================================================================
if ($FunctionsOnly) { return }

$script:LogPath = $LogFile
if ($script:LogPath -eq '') { $script:LogPath = Join-Path $PSScriptRoot 'signal_stats_35d.log' }
try { [System.IO.File]::WriteAllText($script:LogPath, '', $utf8NoBom) } catch { }

if ($OutFile -eq '') { $OutFile = Join-Path $PSScriptRoot '换挡统计.xlsx' }
$outDir = Split-Path -Parent $OutFile
if ($outDir -ne '' -and -not (Test-Path -LiteralPath $outDir)) { Fail ('输出目录不存在: ' + $outDir) }

Enter-Phase 'INIT'
Write-Log ('脚本版本: ' + $script:SigStatsVer + '   (终止状态结束 / 链式档位)')

# ---- 残留 Excel 进程处理（会锁住数据文件，导致转写读到错误内容）----
try {
    $xlProcs = @(Get-Process -Name EXCEL -ErrorAction SilentlyContinue)
    if ($xlProcs.Count -gt 0) {
        $pidTxt = (($xlProcs | ForEach-Object { $_.Id }) -join ',')
        if ($KillExcel) {
            Write-Log ('发现 ' + $xlProcs.Count + ' 个 EXCEL.EXE（PID ' + $pidTxt + '），按 -KillExcel 结束它们') 'WARN'
            foreach ($xp in $xlProcs) { try { Stop-Process -Id $xp.Id -Force -ErrorAction Stop } catch { } }
            Start-Sleep -Milliseconds 800
        } else {
            Write-Log ('发现 ' + $xlProcs.Count + ' 个 EXCEL.EXE 正在运行（PID ' + $pidTxt + '）—— 若处理异常，请先关闭 Excel 或加参数 -KillExcel') 'WARN'
        }
    }
} catch { }

try { Assert-Config } catch {
    Write-Log ('配置校验失败: ' + $_.Exception.Message) 'ERROR'
    throw
}
Write-Log '========== 35D 换挡统计（档位信号驱动） =========='
Write-Log ('脚本目录 : ' + $PSScriptRoot)
Write-Log $cfgNote
Write-Log ('值映射   : ' + $confFile + '  信号组=' + $confGroups.Count)
Write-Log $stateNote
Write-Log ('阈值     : EventGap=' + $Cfg.EventGap + 's  StatePad=' + $Cfg.StatePad + 's  MinShiftMs=' + $Cfg.MinShiftMs + '  MinPhaseMs=' + $Cfg.MinPhaseMs)
Write-Log ('输出     : ' + $OutFile)

# ============================ 文件枚举 ============================
$files = @()
if ($InFile -ne '') {
    if (-not (Test-Path -LiteralPath $InFile)) { Fail ('输入文件不存在: ' + $InFile) }
    $files = @((Resolve-Path -LiteralPath $InFile).Path)
}
else {
    $files = @(Get-ChildItem -LiteralPath $PSScriptRoot -File -ErrorAction SilentlyContinue |
        Where-Object {
            $_.Name -match '\.(csv|ascii|txt)$' -and
            $_.Name -notlike '*_plain*' -and
            $_.Name -notlike 'value_map*' -and
            $_.Name -notlike 'config*' -and
            $_.Name -notlike 'sample_*' -and
            $_.Name -notlike 'scenario_*' -and
            $_.Name -notlike 'enum_probe*'
        } | Sort-Object Name | ForEach-Object { $_.FullName })
}
if ($files.Count -eq 0) { Fail '当前目录下没有 csv / ascii / txt 数据文件' }
Write-Log ('待处理文件: ' + $files.Count + ' 个')
foreach ($f0 in $files) { Write-Log ('  ' + [System.IO.Path]::GetFileName($f0)) }
Exit-Phase

# ============================================================================
#  二、逐文件解析 + 双轨跟踪
# ============================================================================
Enter-Phase 'PARSE'

$gearEvents = @{ '中桥' = (New-Object System.Collections.ArrayList); '后桥' = (New-Object System.Collections.ArrayList) }
$stateSegs = @{ '中桥' = (New-Object System.Collections.ArrayList); '后桥' = (New-Object System.Collections.ArrayList) }
$fileInfo = New-Object System.Collections.ArrayList
$nTotalRows = 0
$badGear = 0
$shortRow = 0
$script:StCount = @{ '中桥' = 0; '后桥' = 0 }
$script:UnknownStates = @{}
$script:BadRaw = @{}

function Add-BadRaw {
    param([string]$Kind, [string]$Val, [string]$Sig, [int]$Count = 1)
    $k = $Kind + '|' + $Val
    if (-not $script:BadRaw.ContainsKey($k)) {
        $script:BadRaw[$k] = @{ Kind = $Kind; Val = $Val; Cnt = 0; Sig = $Sig }
    }
    $script:BadRaw[$k].Cnt = [int]$script:BadRaw[$k].Cnt + $Count
}
$script:SchedChanges = @{ '中桥' = 0; '后桥' = 0 }
$tempFiles = New-Object System.Collections.ArrayList

foreach ($fp in $files) {
    $fi = New-Object System.IO.FileInfo -ArgumentList $fp
    # 安全护栏：记录源文件指纹，处理完后核对，任何改动都立刻报错
    $srcLen0 = $fi.Length
    $srcTime0 = $fi.LastWriteTimeUtc
    Write-Log ('---- ' + $fi.Name + '  (' + [math]::Round($fi.Length / 1MB, 2) + ' MB) ----')

    # ---- 明文探测 / 转写 ----
    $srcPath = $fp
    $transcribed = 'N'
    if (-not $NoTranscribe) {
        if (Test-IsPlainText $fp) {
            Write-Log '  明文，直接读取'
        }
        else {
            # 明文副本放到系统临时目录，避免在数据目录里创建/删除任何文件
            $tmpRoot = $env:TEMP
            if ([string]::IsNullOrWhiteSpace($tmpRoot)) { $tmpRoot = [System.IO.Path]::GetTempPath() }
            if ([string]::IsNullOrWhiteSpace($tmpRoot)) { $tmpRoot = $fi.DirectoryName }
            $safeName = ($fi.BaseName -replace '[^\w\u4e00-\u9fa5]', '_')
            $plainPath = Join-Path $tmpRoot ('sigstats_' + $safeName + '_plain.dat')

            # 不做任何明文复用：每次都重新转写，保证解析的就是当前源文件
            if (Test-Path -LiteralPath $plainPath) {
                try { Remove-Item -LiteralPath $plainPath -Force } catch { }
            }
            $metaPath = $plainPath + '.meta'
            if (Test-Path -LiteralPath $metaPath) {
                try { Remove-Item -LiteralPath $metaPath -Force } catch { }
            }

            # 只需要"能读"即可；Excel 只是打开看着，不影响我们读取
            $canRead = $false
            try {
                $fsTest = [System.IO.File]::Open($fp, 'Open', 'Read', 'ReadWrite')
                $fsTest.Close()
                $canRead = $true
            } catch { $canRead = $false }
            if (-not $canRead) {
                Fail ('无法读取源文件（被独占锁定）: ' + $fi.Name + ' —— 请关闭占用它的程序，或先运行 kill_excel.bat')
            }

            $attempt = 0
            $goodCopy = $false
            do {
                $attempt++
                # 残留的 EXCEL.EXE 会缓存/锁定文件，导致 VBA 读到被清零的内容
                $stale = @(Get-Process -Name EXCEL -ErrorAction SilentlyContinue)
                if ($stale.Count -gt 0) {
                    Write-Log ('  转写前清理残留 EXCEL.EXE: ' + $stale.Count + ' 个（PID ' + (($stale | ForEach-Object { $_.Id }) -join ',') + '）') 'WARN'
                    foreach ($sp in $stale) { try { Stop-Process -Id $sp.Id -Force -ErrorAction Stop } catch { } }
                    Start-Sleep -Milliseconds 1500
                }

                [void](Show-CopyState -Path $plainPath -Tag ('第' + $attempt + '次 删除前') -Col7 $cRqM -Col8 $cCuM)
                if (Test-Path -LiteralPath $plainPath) { try { Remove-Item -LiteralPath $plainPath -Force } catch { } }
                $metaPath2 = $plainPath + '.meta'
                if (Test-Path -LiteralPath $metaPath2) { try { Remove-Item -LiteralPath $metaPath2 -Force } catch { } }

                $canRead = $false
                try {
                    $fsTest = [System.IO.File]::Open($fp, 'Open', 'Read', 'ReadWrite')
                    $fsTest.Close(); $canRead = $true
                } catch { $canRead = $false }
                if (-not $canRead) {
                    Fail ('无法读取源文件（被独占锁定）: ' + $fi.Name + ' —— 请先运行 kill_excel.bat')
                }

                [void](Show-CopyState -Path $plainPath -Tag ('第' + $attempt + '次 转写前') -Col7 $cRqM -Col8 $cCuM)
                Write-Log ('  检测为密文，走 Excel 转写（第 ' + $attempt + ' 次）')
                $trOk = $true
                try { Invoke-ExcelTranscribe $fp $plainPath } catch { $trOk = $false; Write-Log ('  转写失败: ' + $_.Exception.Message) 'WARN' }

                if ($trOk -and (Test-Path -LiteralPath $plainPath)) {
                    $q = Test-CopyColumns -Path $plainPath -Col7 $cRqM -Col8 $cCuM
                    Write-Log ('  副本质检(前' + $q.Rows + '行): 目标档列非空=' + $q.C7 + '（非零=' + $q.C7NonZero + '）  当前档列非空=' + $q.C8)
                    $goodCopy = ($q.C7 -gt 0 -and $q.C7NonZero -gt 0)
                    if (-not $goodCopy) { Write-Log '  ! 副本不合格（目标档列全 0 或空），准备重试' 'WARN' }
                }
                else {
                    $goodCopy = $false
                }
            } while ((-not $goodCopy) -and ($attempt -lt 3))

            [void](Show-CopyState -Path $plainPath -Tag '转写后·解析前' -Col7 $cRqM -Col8 $cCuM)
            if (-not $goodCopy) {
                if (-not (Test-Path -LiteralPath $plainPath)) {
                    Fail ('VBA 转写未生成文件: ' + $plainPath + '  常见原因：① Excel 里有同名文件打开 ② Excel 进程残留 ③ 文件被 DLP 占用')
                }
                Write-Log '  ! 连续 3 次转写都不合格，继续处理（档位标注会不可信）' 'WARN'
            }
            $srcPath = $plainPath
            $transcribed = 'Y'
            [void]$tempFiles.Add($plainPath)
        }
    }
    else { Write-Log '  -NoTranscribe，直接读取' }

    # ---- 读入（流式：先用前 64 行做表头识别，再逐行流式解析）----
    $encInfo = Get-EncInfo $srcPath
    $rd = @{ Enc = $encInfo.Enc }
    $linesBuf = New-Object System.Collections.ArrayList
    $headSr = New-Object System.IO.StreamReader($srcPath, $encInfo.EncObj, $true, 1048576)
    try {
        for ($i = 0; $i -lt 3000 -and -not $headSr.EndOfStream; $i++) { [void]$linesBuf.Add($headSr.ReadLine()) }
    } finally { $headSr.Close() }
    $lines = $linesBuf.ToArray()
    if ($lines.Length -lt 2) { Write-Log '  跳过（行数不足）' 'WARN'; continue }

    # ---- 表头 ----
    # 兼容：普通 CSV / ASCI(Tab) / 分号分隔 / Excel 的 sep= 行 / 多行表头 / 引号内逗号
    $delim = Detect-Delim $lines[0]
    $hdrIdx = -1
    $scan = [math]::Min(30, $lines.Length)
    $bestCols = -1

    for ($i = 0; $i -lt $scan; $i++) {
        if ($lines[$i] -match '^sep=(.)$') { $delim = [char]$Matches[1]; break }
    }

    for ($i = 0; $i -lt $scan; $i++) {
        $ln = $lines[$i]
        if ($ln -eq '') { continue }
        $d = Detect-Delim $ln
        $parts = Split-CsvLine $ln $d
        $f0 = ([string]$parts[0]).Trim().Trim('"')
        if (-not ($f0 -match '^Time' -or $f0 -ieq 'time' -or $f0 -ieq 'zeit')) { continue }
        if ($parts.Length -gt $bestCols) { $bestCols = $parts.Length; $hdrIdx = $i; $delim = $d }
    }
    if ($hdrIdx -lt 0) { $hdrIdx = 0; $delim = Detect-Delim $lines[0] }
    $delimCh = [char]$delim
    Write-Log ('  表头定位: 缓冲行数=' + $lines.Length + ' 表头下标=' + $hdrIdx + ' 分隔符=[' + $delimCh + '] 候选列数=' + $bestCols + ' 首行长度=' + $lines[0].Length)
    $header = Split-CsvLine $lines[$hdrIdx] $delimCh
    $colCount = $header.Length
    Write-Log ('  表头切分结果: ' + $colCount + ' 列  (CsvOk=' + $script:CsvOk + ')')

    $dataStart = $hdrIdx + 1
    $guard = 0
    while ($dataStart -lt $lines.Length -and $guard -lt 20) {
        $guard++
        $t2 = $lines[$dataStart]
        if ($t2 -eq '') { $dataStart++; continue }
        $f0 = ([string](Split-CsvLine $t2 $delimCh)[0]).Trim()
        $num2 = 0.0
        if ([double]::TryParse($f0, [System.Globalization.NumberStyles]::Float, $inv, [ref]$num2)) { break }
        $dataStart++
    }

    # 表头字段数少于数据行时，说明表头可能有合并单元格/缺列，用数据行补齐列名
    if ($dataStart -lt $lines.Length) {
        $dcols = (Split-CsvLine $lines[$dataStart] $delimCh).Length
        if ($dcols -gt $colCount) {
            Write-Log ('  表头列数(' + $colCount + ') 少于数据列数(' + $dcols + ')，已按数据列数补齐') 'WARN'
            $colCount = $dcols
        }
    }

    # ---- 列定位（写死：按配置里的名字子串匹配，取第一个命中）----
    $cTime = -1; $cStM = -1; $cStR = -1; $cRqM = -1; $cRqR = -1; $cCuM = -1; $cCuR = -1

    function Find-Col {
        param([string]$Key)
        if ([string]::IsNullOrWhiteSpace($Key)) { return -1 }
        $keys = @($Key -split '[,，;；]' | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })
        # ① 短名精确匹配（取最后一个 :: 之后的部分）
        foreach ($k in $keys) {
            for ($ci = 0; $ci -lt $colCount; $ci++) {
                $hn = ([string]$header[$ci]).Trim()
                $p2 = $hn.LastIndexOf('::')
                if ($p2 -ge 0) { $hn = $hn.Substring($p2 + 2).Trim() }
                if ([string]::Equals($hn, $k, [System.StringComparison]::OrdinalIgnoreCase)) { return $ci }
            }
        }
        # ② 退回子串匹配
        foreach ($k in $keys) {
            for ($ci = 0; $ci -lt $colCount; $ci++) {
                $hn = ([string]$header[$ci]).Trim()
                if ($hn.IndexOf($k, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) { return $ci }
            }
        }
        return -1
    }

    $cTime = Find-Col 'Time'
    if ($cTime -lt 0) { $cTime = Find-Col 'time' }
    if ($cTime -lt 0) { $cTime = Find-Col 'Zeit' }
    $DefCols = @{
        ColStateM = 'TCU1_GSEQva_e_GearShiftStat'
        ColStateR = 'TCU2_GSEQva_e_GearShiftStat,TCU2_GSEQ'
        ColReqdM  = 'TC1_T1_TrsmReqdGr,TCU1_T1_TrsmReqdGr'
        ColReqdR  = 'TC1_T2_TrsmReqdGr,TCU1_T2_TrsmReqdGr,TC2_T2_TrsmReqdGr,TCU2_T2_TrsmReqdGr'
        ColCurrM  = 'ETC2_T1_TrsmCurrGr,ETC2_TCU1_T1_TrsmCurrGr'
        ColCurrR  = 'ETC2_T2_TrsmCurrGr,ETC2_TCU2_T2_TrsmCurrGr'
    }
    function Find-Col-Default {
        param([string]$CfgKey)
        $v = Find-Col ([string]$script:Cfg[$CfgKey])
        if ($v -lt 0 -and $DefCols.ContainsKey($CfgKey)) {
            $v = Find-Col ([string]$DefCols[$CfgKey])
            if ($v -ge 0) { Write-Log ('  ! 配置的 ' + $CfgKey + ' 未匹配到列，已改用内置默认值') 'WARN' }
        }
        return $v
    }
    $cStM = Find-Col-Default 'ColStateM'
    $cStR = Find-Col-Default 'ColStateR'
    $cRqM = Find-Col-Default 'ColReqdM'
    $cRqR = Find-Col-Default 'ColReqdR'
    $cCuM = Find-Col-Default 'ColCurrM'
    $cCuR = Find-Col-Default 'ColCurrR'

    # 打印全部列（最多 30 列），便于核对表头
    Write-Log ('  全部列（共 ' + $colCount + ' 列）:')
    for ($ci = 0; $ci -lt [math]::Min(30, $colCount); $ci++) {
        Write-Log ('    [' + ($ci + 1) + '] ' + ([string]$header[$ci]).Trim())
    }

    # 打印每个角色命中的列全名 + 所有候选（同名信号可能是不同组的两个列）
    $roles = @(
        @('状态M', $cStM, $Cfg.ColStateM), @('状态R', $cStR, $Cfg.ColStateR),
        @('目标M', $cRqM, $Cfg.ColReqdM),  @('目标R', $cRqR, $Cfg.ColReqdR),
        @('当前M', $cCuM, $Cfg.ColCurrM),  @('当前R', $cCuR, $Cfg.ColCurrR)
    )
    foreach ($rl in $roles) {
        if ([int]$rl[1] -lt 0) {
            $kw = [string]$rl[2]
            $near = @()
            for ($cj = 0; $cj -lt $colCount; $cj++) {
                $hn2 = ([string]$header[$cj]).Trim()
                foreach ($pat in @('TrsmReqdGr','TrsmCurrGr','GearShiftStat','Trsm')) {
                    if ($hn2.IndexOf($pat, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) { $near += ('[' + ($cj + 1) + '] ' + $hn2); break }
                }
            }
            if ($near.Count -gt 0) { Write-Log ('    近似列名: ' + (($near | Select-Object -Unique) -join '  ||  ')) 'WARN' }
            $toks = @($kw -split '[,，;；]' | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })
            Write-Log ('    关键字分词: [' + ($toks -join '] [') + ']') 'WARN'
            $codes = (($kw.ToCharArray() | ForEach-Object { [int]$_ }) -join ',')
            Write-Log ('  ! ' + $rl[0] + ' 未找到列（关键字=[' + $kw + '] 长度=' + $kw.Length + ' 字符码=' + $codes + '）—— 请检查 config.txt 的列名') 'WARN'
            continue
        }
        $full = ([string]$header[[int]$rl[1]]).Trim()
        Write-Log ('  ' + $rl[0] + ' -> 第' + ([int]$rl[1] + 1) + '列  [' + $full + ']')
        # 所有包含该关键字的列
        $cands = @()
        for ($ci = 0; $ci -lt $colCount; $ci++) {
            if (([string]$header[$ci]).IndexOf([string]$rl[2], [System.StringComparison]::OrdinalIgnoreCase) -ge 0) { $cands += ([string]$ci) }
        }
        if ($cands.Count -gt 1) {
            Write-Log ('  ! ' + $rl[0] + ' 有 ' + $cands.Count + ' 个候选列: ' + (($cands | ForEach-Object { '第' + ([int]$_ + 1) + '列' }) -join ', ') + '，已取第一个') 'WARN'
        }
    }
    # 数据行字段数分布 + 各列实际取值样本（一次遍历完成，避免重复切分与重复规范化）
    $fc = @{}
    $chkList = @(
        @('目标M', $cRqM), @('目标R', $cRqR), @('当前M', $cCuM), @('当前R', $cCuR),
        @('状态M', $cStM), @('状态R', $cStR)
    )
    $chkSeen = @()
    $chkDone = @()
    foreach ($chk in $chkList) { $chkSeen += @{}; $chkDone += $false }
    $canonMemo = @{}
    $lim0 = [math]::Min(3000, $lines.Length - $dataStart)
    for ($k0 = 0; $k0 -lt $lim0; $k0++) {
        $l0 = $lines[$dataStart + $k0]
        if ($l0.Length -eq 0) { continue }
        $t0v = Split-CsvLine $l0 $delimCh
        $n0 = $t0v.Length
        if (-not $fc.ContainsKey($n0)) { $fc[$n0] = 0 }
        $fc[$n0]++
        for ($qi = 0; $qi -lt $chkList.Count; $qi++) {
            if ($chkDone[$qi]) { continue }
            $qc = [int]$chkList[$qi][1]
            if ($qc -lt 0 -or $n0 -le $qc) { continue }
            $rawV = $t0v[$qc]
            if ($canonMemo.ContainsKey($rawV)) { $vv2 = $canonMemo[$rawV] }
            else { $vv2 = Get-CanonVal $rawV; $canonMemo[$rawV] = $vv2 }
            if ($vv2 -eq '') { continue }
            $seen = $chkSeen[$qi]
            if (-not $seen.ContainsKey($vv2)) { $seen[$vv2] = 0 }
            $seen[$vv2]++
            if ($seen.Count -ge 8) { $chkDone[$qi] = $true }
        }
    }
    $fcTxt = (($fc.Keys | Sort-Object) | ForEach-Object { '[' + $_ + '项]×' + $fc[$_] }) -join '  '
    Write-Log ('  数据行字段数分布: ' + $(if ($fcTxt -ne '') { $fcTxt } else { '（无数据行）' }))

    # 找到列后，立即展示该列在前 3000 行里出现过的实际取值
    for ($qi = 0; $qi -lt $chkList.Count; $qi++) {
        $chk = $chkList[$qi]
        if ([int]$chk[1] -lt 0) { continue }
        $seen = $chkSeen[$qi]
        $txt = if ($seen.Count -gt 0) { (($seen.Keys | Sort-Object) -join ', ') } else { '（前3000行全空）' }
        Write-Log ('  ' + $chk[0] + ' 实际取值样本: ' + $txt)
    }
    if ($cTime -lt 0) { $cTime = 0 }
    if ($cStM -ge 0 -and $cStM -eq $cStR) { Write-Log '  状态列 M/R 指向同一列，后桥将无阶段数据' 'WARN'; $cStR = -1 }
    if ($cRqM -ge 0 -and $cRqM -eq $cRqR) { Write-Log '  目标档列 M/R 指向同一列' 'WARN'; $cRqR = -1 }
    if ($cCuM -ge 0 -and $cCuM -eq $cCuR) { Write-Log '  当前档列 M/R 指向同一列' 'WARN'; $cCuR = -1 }
    if ($cRqM -lt 0 -and $cCuM -lt 0) { Write-Log '  跳过（未找到档位列）' 'WARN'; continue }

    Write-Log ('  格式: ' + $(if ($delim -eq "`t") { 'ASCI(Tab)' } else { 'CSV' }) + '  编码=' + $rd.Enc +
               '  表头行=' + ($hdrIdx + 1) + '  数据起=' + ($dataStart + 1) + '  列数=' + $colCount)
    $hdrHead = ($header | Select-Object -First 4 | ForEach-Object { $_.Trim() }) -join ' | '
    Write-Log ('  表头前4列: ' + $hdrHead)
    if ($dataStart -lt $lines.Length) {
        $dHead = ($lines[$dataStart].Split($delimCh) | Select-Object -First 4 | ForEach-Object { $_.Trim() }) -join ' | '
        Write-Log ('  首行数据  : ' + $dHead)
    }
    # 原始数据行诊断：直接看字节结构，判断分隔符/字段数
    if ($dataStart -lt $lines.Length) {
        $raw0 = $lines[$dataStart]
        $show = $raw0
        if ($show.Length -gt 200) { $show = $show.Substring(0, 200) + '…' }
        Write-Log ('  数据行原文: [' + $show + ']  (长度=' + $raw0.Length + ', 逗号=' + ([regex]::Matches($raw0, ',').Count) + ', 分号=' + ([regex]::Matches($raw0, ';').Count) + ', Tab=' + ([regex]::Matches($raw0, "`t").Count) + ')')
        $raw1 = ''
        if ($dataStart + 1 -lt $lines.Length) { $raw1 = $lines[$dataStart + 1] }
        if ($raw1.Length -gt 200) { $raw1 = $raw1.Substring(0, 200) + '…' }
        Write-Log ('  次行原文  : [' + $raw1 + ']  (长度=' + $raw1.Length + ')')
    }
    Write-Log ('  列: time=' + ($cTime + 1) + ' 状态M=' + ($cStM + 1) + ' 状态R=' + ($cStR + 1) +
               ' 目标M=' + ($cRqM + 1) + ' 目标R=' + ($cRqR + 1) + ' 当前M=' + ($cCuM + 1) + ' 当前R=' + ($cCuR + 1))

    # 原始值 -> 档序号 的缓存：档位原始值只有少数几种，避免每行重复解析
    $RCache = @{}; $CCache = @{}

    # ---- 双轨跟踪器 ----
    $tk = @{}
    foreach ($bk in @('中桥', '后桥')) {
        $tk[$bk] = @{
            SchedPrev = $UNSET; CurPrev = $UNSET; CurPrevS = ''; ReqdPrevS = ''; Ev = $null
            StPrev = $null; StT0 = 0.0; StSched = ''; StCur = ''
            StPhase = 'IDLE'; StZeroStart = 0.0; StCount = 0
        }
    }

    $nRows = 0
    $tFirst = $null
    $tLast = $null
    $shortRows = 0
    $shortMax = 0
    $nRows = 0; $tFirst = $null; $tLast = $null
    $shortRows = 0; $shortMax = 0

    if ($script:CoreOk) {
        # ---------- C# 内核 ----------
        $currMap = New-Object 'System.Collections.Generic.Dictionary[int,int]'
        foreach ($k in $Cfg.CurrMap.Keys) { $kk = Get-ValKey ([string]$k); if ($kk -ne '') { $currMap[[int]$kk] = [int]$Cfg.CurrMap[$k] } }
        $reqdMap = New-Object 'System.Collections.Generic.Dictionary[int,int]'
        foreach ($k in $Cfg.ReqdMap.Keys) { $kk = Get-ValKey ([string]$k); if ($kk -ne '') { $reqdMap[[int]$kk] = [int]$Cfg.ReqdMap[$k] } }
        $currText = New-Object 'System.Collections.Generic.Dictionary[string,int]'
        foreach ($k in $script:CurrText.Keys) { $currText[[string]$k] = [int]$script:CurrText[$k] }
        $reqdText = New-Object 'System.Collections.Generic.Dictionary[string,int]'
        foreach ($k in $script:ReqdText.Keys) { $reqdText[[string]$k] = [int]$script:ReqdText[$k] }

        # ---- 文件指纹（与 C# 内部对比，确认是否同一份文件）----
        try {
            $fiChk = New-Object System.IO.FileInfo -ArgumentList $srcPath
            $md5p = [System.Security.Cryptography.MD5]::Create()
            $fsChk = [System.IO.File]::OpenRead($srcPath)
            try { $bufChk = New-Object 'byte[]' 1048576; $gotChk = $fsChk.Read($bufChk, 0, $bufChk.Length) } finally { $fsChk.Close() }
            $hashChk = ($md5p.ComputeHash($bufChk, 0, $gotChk) | ForEach-Object { $_.ToString('x2') }) -join ''
            $md5p.Dispose()
            Write-Log ('  PS 实际打开: 长度=' + $fiChk.Length + '  前1MB-MD5=' + $hashChk)
        } catch { }

        $segM = New-Object 'System.Collections.Generic.List[Seg35]'
        $segR = New-Object 'System.Collections.Generic.List[Seg35]'
        $evM  = New-Object 'System.Collections.Generic.List[Ev35]'
        $evR  = New-Object 'System.Collections.Generic.List[Ev35]'
        $nRows = 0; [double]$tFirst = 0; [double]$tLast = 0
        $shortRows = 0; $shortMax = 0; $changedM = 0; $changedR = 0; $badGear = 0
        $rawRqM = 0; $rawRqR = 0; $rawCuM = 0; $rawCuR = 0
        $rqDist = $null; $cuDist = $null; $rqSamples = $null; $cuSamples = $null
        $rowSamples = $null; $csColNon = $null; $csFieldHist = $null
        $traceOut = $null; $assertOut = $null
        $badRawOut = $null

        # 调速阶段对应的状态值（用于把空档间隙计入调速）
        $disStates = New-Object 'System.Collections.Generic.List[string]'
        $speedStates = New-Object 'System.Collections.Generic.List[string]'
        foreach ($vk in $script:PhaseOf.Keys) {
            if ([int]$script:PhaseOf[$vk] -eq 3) { $speedStates.Add([string]$vk) }
            if ([int]$script:PhaseOf[$vk] -eq 2) { $disStates.Add([string]$vk) }
        }
        Write-Log ('  调速状态值: [' + (($speedStates | ForEach-Object { $_ }) -join ',') + ']')
        Write-Log ('  调用参数: cTime=' + $cTime + ' cStM=' + $cStM + ' cStR=' + $cStR +
                   ' cRqM=' + $cRqM + ' cRqR=' + $cRqR + ' cCuM=' + $cCuM + ' cCuR=' + $cCuR +
                   ' 列数=' + $colCount + ' 数据起=' + $dataStart + ' 表头行=' + $hdrIdx)
        Write-Log ('  表头内容: [6]=' + $(if ($colCount -gt 6) { ([string]$header[6]).Trim() } else { 'N/A' }) +
                   '  [7]=' + $(if ($colCount -gt 7) { ([string]$header[7]).Trim() } else { 'N/A' }))
        [Parse35]::Run($srcPath, $encInfo.EncObj, $dataStart, $delimCh, $colCount,
            $cTime, $cStM, $cStR, $cRqM, $cRqR, $cCuM, $cCuR,
            $currMap, $reqdMap, $currText, $reqdText, [double]$Cfg.EventGap, $fi.Name,
            $segM, $segR, $evM, $evR,
            [ref]$nRows, [ref]$tFirst, [ref]$tLast, [ref]$shortRows, [ref]$shortMax,
            [ref]$changedM, [ref]$changedR, [ref]$badGear, [ref]$badRawOut,
            [ref]$rawRqM, [ref]$rawRqR, [ref]$rawCuM, [ref]$rawCuR,
            [ref]$rqDist, [ref]$cuDist, [ref]$rqSamples, [ref]$cuSamples, [ref]$rowSamples,
            [ref]$csColNon, [ref]$csFieldHist, [ref]$traceOut, [ref]$assertOut,
            $null, $null, $speedStates, $disStates)

        if ($nRows -gt 0 -and -not [double]::IsNaN($tFirst)) { $tFirst = [double]$tFirst } else { $tFirst = $null }

        foreach ($sg in $segM) { [void]$stateSegs['中桥'].Add($sg) }
        foreach ($sg in $segR) { [void]$stateSegs['后桥'].Add($sg) }
        function Convert-Ev {
            param($ev)
            $pd = @{}
            if ($null -ne $ev.Phases) {
                foreach ($k in $ev.Phases.Keys) {
                    $nm = Get-StateText ([string]$k)
                    $pd[$nm] = [double]$ev.Phases[$k] * 1000.0
                }
            }
            $sq = New-Object System.Collections.ArrayList
            if ($null -ne $ev.SeqVals) {
                foreach ($sv in $ev.SeqVals) { [void]$sq.Add((Get-StateText ([string]$sv))) }
            }
            # 档位显示名：把"最近一次"的原始值翻译成档位名；没有值就显示 ?
            $fg = -999; $tg = -999
            if (-not [string]::IsNullOrWhiteSpace([string]$ev.FromName)) { $o = 0; if ([int]::TryParse([string]$ev.FromName, [ref]$o)) { $fg = $o } }
            if (-not [string]::IsNullOrWhiteSpace([string]$ev.ToName)) { $o2 = 0; if ([int]::TryParse([string]$ev.ToName, [ref]$o2)) { $tg = $o2 } }
            $fn = ''
            if (-not [string]::IsNullOrWhiteSpace([string]$ev.FromRaw)) {
                $fn = Get-GearLabel ([string]$ev.FromRaw) 'Curr'
                if ($fn -eq '') { $fn = Get-GearLabel ([string]$ev.FromRaw) 'Reqd' }
            }
            if ($fn -eq '' -and $fg -ne -999) { $fn = Get-GearName $fg }
            if ($fn -eq '') { $fn = '?' }
            $tn = ''
            if (-not [string]::IsNullOrWhiteSpace([string]$ev.ToRaw)) { $tn = Get-GearLabel ([string]$ev.ToRaw) 'Reqd' }
            if ($tn -eq '' -and $tg -ne -999) { $tn = Get-GearName $tg }
            if ($tn -eq '') { $tn = '?' }
            # 时长 = 各阶段之和；结束时间 = 起始 + 时长，三者自洽
            $sumMs = 0.0
            foreach ($v2 in $pd.Values) { $sumMs += [double]$v2 }
            # 结束时间由状态决定（回到0那一刻），时长由它算出来
            $durReal = ([double]$ev.T1 - [double]$ev.T0) * 1000.0
            return @{
                File = $ev.File; T0 = $ev.T0; T1 = $ev.T1; DurMS = $durReal
                RawAtStart = [string]$ev.RawAtStart
                FromG = $ev.FromG; ToG = $ev.ToG; Done = $ev.Done
                FromName = $fn; ToName = $tn
                CurSeen = $ev.CurSeen
                Seq = ($sq -join '→'); PhaseDur = $pd; SeqVals = $ev.SeqVals
            }
        }
        foreach ($ev in $evM) { [void]$gearEvents['中桥'].Add((Convert-Ev $ev)) }
        foreach ($ev in $evR) { [void]$gearEvents['后桥'].Add((Convert-Ev $ev)) }

        $script:SchedChanges['中桥'] = [int]$script:SchedChanges['中桥'] + $changedM
        $script:SchedChanges['后桥'] = [int]$script:SchedChanges['后桥'] + $changedR
        foreach ($k in $badRawOut.Keys) {
            $parts = $k.Split('|')
            Add-BadRaw $parts[0] $parts[1] '' $badRawOut[$k]
        }
        if ($nRows -gt 0) {
            if ($rawRqM -eq 0) {
                Write-Log ('  ! 目标档(中桥)列全程为空：这份数据没有记录该信号') 'WARN'
                if ($rawCuM -gt 0) {
                    Write-Log '  ! 当前档有值但目标档全空 —— 若 Excel 里该列明明有值，说明明文副本与源不一致：删掉 *_plain.dat 和 *_plain.dat.meta 后重跑' 'WARN'
                }
            }
            if ($rawCuM -eq 0) { Write-Log ('  ! 当前档(中桥)列全程为空：这份数据没有记录该信号') 'WARN' }
            Write-Log ('  档位原始样本: 目标(中/后)=' + $rawRqM + '/' + $rawRqR + '  当前(中/后)=' + $rawCuM + '/' + $rawCuR)
            if ($null -ne $rqDist -and $rqDist.Count -gt 0) {
                $dt = ($rqDist.GetEnumerator() | Sort-Object Value -Descending | Select-Object -First 8 | ForEach-Object { $_.Key + '×' + $_.Value }) -join '  '
                Write-Log ('  目标档取值分布: ' + $dt + '   (共 ' + $rqDist.Count + ' 种)')
                if ($rqDist.Count -eq 1) { Write-Log '  ! 目标档只有一种取值 —— 该信号在本段数据里没有变化，无法判定换挡' 'WARN' }
            }
            if ($null -ne $cuDist -and $cuDist.Count -gt 0) {
                $dt2 = ($cuDist.GetEnumerator() | Sort-Object Value -Descending | Select-Object -First 8 | ForEach-Object { $_.Key + '×' + $_.Value }) -join '  '
                Write-Log ('  当前档取值分布: ' + $dt2 + '   (共 ' + $cuDist.Count + ' 种)')
                if ($cuDist.Count -eq 1) { Write-Log '  ! 当前档只有一种取值 —— 该信号在本段数据里没有变化' 'WARN' }
            }
        }



        # 兜底核对：用最朴素的分割再看一遍前若干行"每列有多少非空"
        if ($rawRqM -eq 0) {
            try {
                $sr2 = New-Object System.IO.StreamReader($srcPath, $encInfo.EncObj, $true, 1048576)
                try {
                    for ($sk2 = 0; $sk2 -lt $dataStart; $sk2++) { if ($sr2.EndOfStream) { break }; [void]$sr2.ReadLine() }
                    $colNon = @{}
                    $scanN = 0
                    while (-not $sr2.EndOfStream -and $scanN -lt 20000) {
                        $l3 = $sr2.ReadLine(); if ($l3.Length -eq 0) { continue }
                        $scanN++
                        $t3 = $l3.Split($delimCh)
                        for ($i3 = 0; $i3 -lt $t3.Length; $i3++) {
                            if ($t3[$i3].Trim().Trim('"').Trim() -ne '') {
                                if (-not $colNon.ContainsKey($i3)) { $colNon[$i3] = 0 }
                                $colNon[$i3]++
                            }
                        }
                    }
                    $bits = @()
                    foreach ($k4 in ($colNon.Keys | Sort-Object)) { $bits += ('[列' + $k4 + ']×' + $colNon[$k4]) }
                    Write-Log ('  兜底扫描(前' + $scanN + '行) 每列非空数: ' + ($bits -join '  ')) 'WARN'
                    Write-Log ('  兜底扫描结论: 目标档列(索引 ' + $cRqM + ') 有 ' + $(if ($colNon.ContainsKey($cRqM)) { $colNon[$cRqM] } else { 0 }) + ' 个非空值') 'WARN'
                } finally { $sr2.Close() }
            } catch { Write-Log ('  兜底扫描失败: ' + $_.Exception.Message) 'WARN' }
        }
        if ($null -ne $rqSamples -and $rqSamples.Count -gt 0) {
            foreach ($rs in $rqSamples) { Write-Log ('  目标档首次非空 ' + $rs) }
        } else {
            Write-Log '  目标档列：全文件没有任何非空值' 'WARN'
        }
        if ($null -ne $cuSamples -and $cuSamples.Count -gt 0) {
            foreach ($cs in $cuSamples) { Write-Log ('  当前档首次非空 ' + $cs) }
        } else {
            Write-Log '  当前档列：全文件没有任何非空值' 'WARN'
        }
        # 首行补初始档位：最开始的段若档位为空，用之后第一个有效值回填
        foreach ($bkFill in @('中桥','后桥')) {
            $segList = $stateSegs[$bkFill]
            if ($segList.Count -eq 0) { continue }
            $firstS = ''; $firstC = ''
            foreach ($sg in $segList) {
                if ($firstS -eq '' -and [string]$sg.Sched -ne '') { $firstS = [string]$sg.Sched }
                if ($firstC -eq '' -and [string]$sg.Cur -ne '') { $firstC = [string]$sg.Cur }
            }
            if ($firstS -ne '' -or $firstC -ne '') {
                if ($firstS -eq '') { $firstS = $firstC }
                if ($firstC -eq '') { $firstC = $firstS }
                foreach ($sg in $segList) {
                    if ([string]$sg.Sched -eq '') { $sg.Sched = $firstS }
                    if ([string]$sg.Cur -eq '') { $sg.Cur = $firstC }
                }
            }
        }

        # 一致性检查：有换挡事件，但目标档全程只有一个取值 -> 档位标注不可信
        $schSet = @{}
        foreach ($sgc in $stateSegs['中桥']) {
            $sv2 = [string]$sgc.Sched
            if ($sv2 -ne '') { if (-not $schSet.ContainsKey($sv2)) { $schSet[$sv2] = 0 }; $schSet[$sv2]++ }
        }
        if ($gearEvents['中桥'].Count -gt 0 -and $schSet.Count -le 1) {
            $only = if ($schSet.Count -eq 1) { ($schSet.Keys | Select-Object -First 1) } else { '无' }
            Write-Log ('  ! 有 ' + $gearEvents['中桥'].Count + ' 次换挡，但目标档全程只有一种取值(' + $only + ') —— 档位标注不可信，请核对目标档信号') 'WARN'
        }
        $diagN = 0
        foreach ($evd in $gearEvents['中桥']) {
            if ($diagN -ge 3) { break }
            $diagN++
            Write-Log ('  事件#' + $diagN + ' 起点原文: [' + [string]$evd.RawAtStart + ']')
        }
        $script:StCount['中桥'] = [int]$script:StCount['中桥'] + [int][Parse35]::_stCount[0]
        $script:StCount['后桥'] = [int]$script:StCount['后桥'] + [int][Parse35]::_stCount[1]
    }
    else {
        Fail 'C# 解析内核未能编译（环境缺少 Add-Type 支持），无法继续'
    }
    $nTotalRows += $nRows
    if ($shortRows -gt 0) {
        Write-Log ('  ! 字段不足的行: ' + $shortRows + ' / ' + $nRows + '  （最多只到 ' + $shortMax + ' 列，表头 ' + $colCount + ' 列）') 'WARN'
    }
    Write-Log ('  行=' + $nRows + '  中桥事件=' + $gearEvents['中桥'].Count + '  后桥事件=' + $gearEvents['后桥'].Count +
               '  状态段M=' + $stateSegs['中桥'].Count + '  状态段R=' + $stateSegs['后桥'].Count)
    Write-Log ('  档位诊断: 目标档变化 中桥=' + $script:SchedChanges['中桥'] + ' 后桥=' + $script:SchedChanges['后桥'] +
               '  无法解析=' + $badGear + '  未定义取值=' + $(if ($script:BadRaw.Count -gt 0) { (($script:BadRaw.Keys | Sort-Object | ForEach-Object { $script:BadRaw[$_].Sig + '=' + $script:BadRaw[$_].Val + '×' + $script:BadRaw[$_].Cnt }) -join ' ') } else { '无' }))
}
if ($script:BadRaw.Count -gt 0) {
    $brTxt = ($script:BadRaw.Keys | Sort-Object | ForEach-Object {
        $b = $script:BadRaw[$_]
        [string]$b.Sig + '=' + [string]$b.Val + '(×' + [string]$b.Cnt + ')'
    }) -join '  '
    Write-Log ('未定义档位取值（已忽略该采样，不影响事件跟踪）: ' + $brTxt) 'WARN'
}
Exit-Phase ('累计行 ' + $nTotalRows)

# ============================================================================
#  三、事件窗口 + 阶段归属 + 物理校验
# ============================================================================
Enter-Phase 'ANALYZE'

$pad = [double]$Cfg.StatePad
$minPhase = [double]$Cfg.MinPhaseMs
$badList = New-Object System.Collections.ArrayList
$ck = @{
    Short = 0; Unfinished = 0; OrderBad = 0; PhaseSumBad = 0; Unassign = 0
    ToN_NoDis = 0; ToN_HasSpd = 0; ToN_HasEng = 0
    FromN_HasDis = 0; FromN_NoSpd = 0; FromN_NoEng = 0
    Swap_Missing = 0; TinyPhase = 0
}

function Add-Bad {
    param($Ev, [string]$Kind, [string]$Msg)
    $Ev.Bad = $true
    [void]$badList.Add(@([string]$Ev.File, [double]$Ev.T0, [string]$Kind, $Msg))
}

foreach ($bk in @('中桥', '后桥')) {
    # 按文件分组（不同文件时间轴都从 0 附近开始）
    $byFile = [ordered]@{}
    foreach ($ev0 in $gearEvents[$bk]) {
        $fn = [string]$ev0.File
        if (-not $byFile.Contains($fn)) { $byFile[$fn] = @{ Evs = (New-Object System.Collections.ArrayList); Segs = (New-Object System.Collections.ArrayList) } }
        [void]$byFile[$fn].Evs.Add($ev0)
    }
    foreach ($sg0 in $stateSegs[$bk]) {
        $fn = [string]$sg0.File
        if (-not $byFile.Contains($fn)) { $byFile[$fn] = @{ Evs = (New-Object System.Collections.ArrayList); Segs = (New-Object System.Collections.ArrayList) } }
        [void]$byFile[$fn].Segs.Add($sg0)
    }

    foreach ($fn in $byFile.Keys) {
        $evs = @($byFile[$fn].Evs | Sort-Object { [double]$_.T0 })
        $segs = @($byFile[$fn].Segs | Sort-Object { [double]$_.T0 })
        if ($evs.Count -eq 0) { continue }

        # 事件窗口：分界 = (上次 T1 + 下次 T0) / 2
        $bounds = New-Object System.Collections.ArrayList
        $prevEdge = [double]$evs[0].T0 - $pad
        for ($i = 0; $i -lt $evs.Count; $i++) {
            $t1i = [double]$evs[$i].T1
            if ($null -eq $evs[$i].T1) { $t1i = [double]$evs[$i].T0 }
            if ($i -lt $evs.Count - 1) { $nextEdge = ($t1i + [double]$evs[$i + 1].T0) / 2.0 }
            else { $nextEdge = $t1i + $pad }
            [void]$bounds.Add(@($prevEdge, $nextEdge))
            $prevEdge = $nextEdge
        }

        $si = 0
        for ($i = 0; $i -lt $evs.Count; $i++) {
            $ev = $evs[$i]
            $t1 = [double]$ev.T1
            if ($null -eq $ev.T1) { $t1 = [double]$ev.T0 }

            # 直接使用事件自带的阶段时长（C# 解析时已累加，含空档补时）
            $phaseDur = @{}
            if ($null -ne $ev.PhaseDur) { foreach ($pk in $ev.PhaseDur.Keys) { $phaseDur[$pk] = [double]$ev.PhaseDur[$pk] } }
            $seqTxt = New-Object System.Collections.ArrayList
            $seqCode = New-Object System.Collections.ArrayList
            $failCnt = 0
            $retryCnt = 0
            $phaseCount = @{}
            if ($null -ne $ev.SeqVals) {
                foreach ($svv in $ev.SeqVals) {
                    $txtv = Get-StateText ([string]$svv)
                    if (-not $phaseCount.ContainsKey($txtv)) { $phaseCount[$txtv] = 0 }
                    $phaseCount[$txtv] = [int]$phaseCount[$txtv] + 1
                    if ($seqTxt.Count -eq 0 -or $seqTxt[$seqTxt.Count - 1] -ne $txtv) { [void]$seqTxt.Add($txtv) }
                    $phv = Get-PhaseOf ([string]$svv)
                    if ($phv -gt 0 -and ($seqCode.Count -eq 0 -or $seqCode[$seqCode.Count - 1] -ne $phv)) { [void]$seqCode.Add($phv) }
                    if ($script:FailSet.ContainsKey([string]$svv)) { $failCnt++ }
                }
            }
            $skipSegmentAssign = $true

            while ($skipSegmentAssign -and $si -lt $segs.Count -and (([double]$segs[$si].T0 + [double]$segs[$si].T1) / 2.0) -lt [double]$bounds[$i][0]) { $si++ }
            $j = $si
            while ((-not $skipSegmentAssign) -and $j -lt $segs.Count) {
                $sg = $segs[$j]
                $mid = ([double]$sg.T0 + [double]$sg.T1) / 2.0
                if ($mid -gt [double]$bounds[$i][1]) { break }
                $j++
                $v = [string]$sg.Val
                if ($v -eq '0') { continue }

                $txt = Get-StateText $v
                if ($txt.StartsWith('未知(')) { $script:UnknownStates[$v] = $true }
                $ph = Get-PhaseOf $v

                $dd = ([double]$sg.T1 - [double]$sg.T0) * 1000.0
                if (-not $phaseDur.ContainsKey($txt)) { $phaseDur[$txt] = 0.0; $phaseCount[$txt] = 0 }
                $phaseDur[$txt] = [double]$phaseDur[$txt] + $dd
                $phaseCount[$txt] = [int]$phaseCount[$txt] + 1

                if ($script:FailSet.ContainsKey($v)) { $failCnt++ }

                if ($seqTxt.Count -eq 0 -or $seqTxt[$seqTxt.Count - 1] -ne $txt) { [void]$seqTxt.Add($txt) }
                if ($ph -gt 0 -and ($seqCode.Count -eq 0 -or $seqCode[$seqCode.Count - 1] -ne $ph)) { [void]$seqCode.Add($ph) }
            }
            foreach ($k2 in $phaseCount.Keys) { if ([int]$phaseCount[$k2] -gt 1) { $retryCnt += ([int]$phaseCount[$k2] - 1) } }

            # 四过程累计（按阶段号归并，进档失败/重试都算进档）
            $p1 = 0.0; $p2 = 0.0; $p3 = 0.0; $p4 = 0.0
            foreach ($k2 in $phaseDur.Keys) {
                if (-not $script:PhaseByName.ContainsKey($k2)) { continue }
                $ph2 = [int]$script:PhaseByName[$k2]
                if ($ph2 -eq 1) { $p1 += [double]$phaseDur[$k2] }
                elseif ($ph2 -eq 2) { $p2 += [double]$phaseDur[$k2] }
                elseif ($ph2 -eq 3) { $p3 += [double]$phaseDur[$k2] }
                elseif ($ph2 -eq 4) { $p4 += [double]$phaseDur[$k2] }
            }

            $durMs = ($t1 - [double]$ev.T0) * 1000.0
            if ($durMs -lt 0) { $durMs = 0 }
            $phaseSum = $p1 + $p2 + $p3 + $p4
            $unassigned = $durMs - $phaseSum

            $ev.DurMs = $durMs
            $ev.Bad = $false
            $ev.P1 = $p1; $ev.P2 = $p2; $ev.P3 = $p3; $ev.P4 = $p4
            $ev.PhaseSum = $phaseSum
            $ev.Unassigned = $unassigned
            $ev.FailCnt = $failCnt
            $ev.RetryCnt = $retryCnt
            $ev.SeqText = $(if ($seqTxt.Count -gt 0) { ($seqTxt -join '→') } else { '/' })
            $ev.PhaseDur = $phaseDur
            $ev.Valid = ($durMs -ge [double]$Cfg.MinShiftMs)

            if (-not $ev.Valid) { $ck.Short++ }
            if (-not $ev.Done) { $ck.Unfinished++ }

            # 阶段顺序必须单调：降扭 < 摘档 < 调速 < 进档
            $orderBad = $false
            for ($q = 1; $q -lt $seqCode.Count; $q++) {
                if ([int]$seqCode[$q] -le [int]$seqCode[$q - 1]) { $orderBad = $true; break }
            }
            if ($orderBad) { $ck.OrderBad++; Add-Bad $ev '阶段顺序异常' ('序列=' + $ev.SeqText) }

            # 物理校验：静态换挡不可能有全部四步
            $toN = ([string]$ev.ToName -eq '空档')
            $fromN = ([string]$ev.FromName -eq '空档')
            $lbl = Get-PairLabel $ev
            if ($toN) {
                if ($p2 -le 0.5) { $ck.ToN_NoDis++; Add-Bad $ev '到空档却没有摘档' ($lbl + ' 摘档=' + [math]::Round($p2, 0) + 'ms') }
                if ($p3 -gt 0.5) { $ck.ToN_HasSpd++; Add-Bad $ev '到空档却有调速' ($lbl + ' 调速=' + [math]::Round($p3, 0) + 'ms') }
                if ($p4 -gt 0.5) { $ck.ToN_HasEng++; Add-Bad $ev '到空档却有进档' ($lbl + ' 进档=' + [math]::Round($p4, 0) + 'ms') }
            }
            if ($fromN) {
                if ($p2 -gt 0.5) { $ck.FromN_HasDis++; Add-Bad $ev '从空档出发却有摘档' ($lbl + ' 摘档=' + [math]::Round($p2, 0) + 'ms') }
                if ($p3 -le 0.5) { $ck.FromN_NoSpd++; Add-Bad $ev '从空档出发缺调速' ($lbl + ' 调速=' + [math]::Round($p3, 0) + 'ms') }
                if ($p4 -le 0.5) { $ck.FromN_NoEng++; Add-Bad $ev '从空档出发缺进档' ($lbl + ' 进档=' + [math]::Round($p4, 0) + 'ms') }
            }
            if (-not $toN -and -not $fromN) {
                if ($p2 -le 0.5) { $ck.Swap_Missing++; Add-Bad $ev '档位互换缺摘档' $lbl }
                if ($p3 -le 0.5) { $ck.Swap_Missing++; Add-Bad $ev '档位互换缺调速' $lbl }
                if ($p4 -le 0.5) { $ck.Swap_Missing++; Add-Bad $ev '档位互换缺进档' $lbl }
            }

            # 阶段合计 vs 事件时长
            if ($unassigned -lt -1.0) { $ck.PhaseSumBad++; Add-Bad $ev '阶段合计超过事件时长' ('时长=' + [math]::Round($durMs, 0) + ' 阶段=' + [math]::Round($phaseSum, 0)) }
            elseif ($unassigned -gt 300.0) { $ck.Unassign++; Add-Bad $ev '未归属时间过长' ('时长=' + [math]::Round($durMs, 0) + ' 阶段=' + [math]::Round($phaseSum, 0) + ' 未归属=' + [math]::Round($unassigned, 0) + 'ms') }

            # 异常短阶段
            foreach ($pn in @('摘档', '调速', '进档')) {
                if (-not $phaseDur.ContainsKey($pn)) { continue }
                $pv = [double]$phaseDur[$pn]
                if ($pv -gt 0.5 -and $pv -le $minPhase) {
                    $ck.TinyPhase++
                    Add-Bad $ev '异常短阶段' ($pn + '=' + [math]::Round($pv, 0) + 'ms ≤ ' + $minPhase + 'ms')
                }
            }
        }
    }
    Write-Log ('  ' + $bk + ': 文件=' + $byFile.Keys.Count + ' 档位事件=' + $gearEvents[$bk].Count + ' 状态序列=' + $script:StCount[$bk])
    if ($gearEvents[$bk].Count -eq 0 -and [int]$script:StCount[$bk] -gt 0) {
        Write-Log ('  ! ' + $bk + ' 有换挡活动但档位事件为 0 —— 请核对目标档/当前档的原始值是否与 config.txt 的 CurrMap/ReqdMap 一致（见 PARSE 阶段的「档位诊断」）') 'WARN'
    }
}
Exit-Phase ('问题 ' + $badList.Count + ' 条')

# ============================================================================
#  四、写 xlsx
# ============================================================================
Enter-Phase 'WRITE'

function Fmt-Phase {
    param([double]$Ms)
    if ($Ms -le 0.5) { return '/' }
    return [double][math]::Round($Ms, 1)
}

function Get-Stat3 {
    param($List)
    if ($null -eq $List -or $List.Count -eq 0) { return @(0.0, 0.0, 0.0) }
    $sum = 0.0; $mn = [double]::MaxValue; $mx = [double]::MinValue
    foreach ($v in $List) {
        $sum += [double]$v
        if ([double]$v -lt $mn) { $mn = [double]$v }
        if ([double]$v -gt $mx) { $mx = [double]$v }
    }
    return @(($sum / $List.Count), $mx, $mn)
}

$pkg = New-Book -Path $OutFile -Names @('换挡事件', '切换统计', '过程时长汇总', '状态分段', '文件清单', '数据校验')
$sheetNo = 1

# ---------------- sheet1 换挡事件（中桥全部在前，后桥拼接到其后） ----------------
$sh = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(6, 24, 10, 13, 13, 10, 14, 8, 50, 10, 10, 10, 10, 11)
Add-SheetRow -Sheet $sh -Bold $true -Values @('序号', '文件', '桥', '起始(s)', '结束(s)', '时长(ms)', '档位切换', '是否失败', '状态序列', '降扭(ms)', '摘档(ms)', '调速(ms)', '进档(ms)', '未归属(ms)')
$seqE = 0
foreach ($bk in @('中桥', '后桥')) {
    foreach ($ev in $gearEvents[$bk]) {
        $seqE++
        Add-SheetRow -Sheet $sh -Bold $false -Values @(
            [int]$seqE, [string]$ev.File, [string]$bk,
            [double][math]::Round([double]$ev.T0, 6),
            [double][math]::Round([double]$ev.T1, 6),
            [double][math]::Round([double]$ev.DurMs, 1),
            (Get-PairLabel $ev),
            $(if ([int]$ev.FailCnt -gt 0) { 'Y' } else { 'N' }),
            [string]$ev.SeqText,
            (Fmt-Phase ([double]$ev.P1)), (Fmt-Phase ([double]$ev.P2)),
            (Fmt-Phase ([double]$ev.P3)), (Fmt-Phase ([double]$ev.P4)),
            [double][math]::Round([double]$ev.Unassigned, 1)
        )
    }
}
Close-SheetXml -Sheet $sh
$sheetNo++

# ---------------- sheet2 切换统计 ----------------
$sh3 = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(24, 8, 16, 8, 14, 14)
Add-SheetRow -Sheet $sh3 -Bold $true -Values @('文件', '桥', '切换类型', '次数', '平均时长(ms)', '合计(ms)')
$sheetNo++
foreach ($bk in @('中桥', '后桥')) {
    $agg = @{}
    foreach ($ev in $gearEvents[$bk]) {
        $lbl = Get-PairLabel $ev
        $key = [string]$ev.File + '|' + $lbl
        if (-not $agg.ContainsKey($key)) { $agg[$key] = @{ File = [string]$ev.File; Lbl = $lbl; Cnt = 0; Dur = 0.0 } }
        $agg[$key].Cnt = [int]$agg[$key].Cnt + 1
        $agg[$key].Dur = [double]$agg[$key].Dur + [double]$ev.DurMs
    }
    foreach ($key in ($agg.Keys | Sort-Object)) {
        $a2 = $agg[$key]
        $avg = 0.0
        if ([int]$a2.Cnt -gt 0) { $avg = [double]$a2.Dur / [double]$a2.Cnt }
        Add-SheetRow -Sheet $sh3 -Bold $false -Values @([string]$a2.File, [string]$bk, [string]$a2.Lbl, [int]$a2.Cnt, [double][math]::Round($avg, 1), [double][math]::Round([double]$a2.Dur, 1))
    }
}
Add-SheetRow -Sheet $sh3 -Bold $false -Values @('')
Add-SheetRow -Sheet $sh3 -Bold $true -Values @('档位定义')
Add-SheetRow -Sheet $sh3 -Bold $true -Values @('信号', '原始值', '档位')
foreach ($k in ($Cfg.CurrMap.Keys | Sort-Object { [int]$_ })) {
    Add-SheetRow -Sheet $sh3 -Bold $false -Values @('当前档', [string]$k, (Get-GearName ([int]$Cfg.CurrMap[$k])))
}
foreach ($k in ($Cfg.ReqdMap.Keys | Sort-Object { [int]$_ })) {
    $dn = Get-GearName ([int]$Cfg.ReqdMap[$k])
    if ($Cfg.NameMap.ContainsKey([string]$k)) { $dn = [string]$Cfg.NameMap[[string]$k] }
    Add-SheetRow -Sheet $sh3 -Bold $false -Values @('目标档', [string]$k, $dn)
}
foreach ($k in ($Cfg.CurrMap.Keys | Sort-Object { [int]$_ })) {
    if (-not $Cfg.NameMap.ContainsKey([string]$k)) { continue }
    Add-SheetRow -Sheet $sh3 -Bold $false -Values @('当前档', [string]$k, [string]$Cfg.NameMap[[string]$k])
}
Close-SheetXml -Sheet $sh3

# ---------------- sheet3 过程时长汇总 ----------------
$metricNames = @('总时长', '降扭', '摘档', '调速', '进档')
$w4 = @(24, 8, 16, 8)
for ($q = 0; $q -lt 15; $q++) { $w4 += 9 }
$w4 += @(12, 14)
$shS = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths $w4
$hdr4 = @('文件', '桥', '切换类型', '次数')
foreach ($mn in $metricNames) { $hdr4 += @(($mn + '_avg'), ($mn + '_max'), ($mn + '_min')) }
$hdr4 += @('阶段合计_avg', '逐条校验')
Add-SheetRow -Sheet $shS -Bold $true -Values $hdr4
$sheetNo++
foreach ($bk in @('中桥', '后桥')) {
    $grp = @{}
    foreach ($ev in $gearEvents[$bk]) {
        $lbl = Get-PairLabel $ev
        $key = [string]$ev.File + '|' + $lbl
        if (-not $grp.ContainsKey($key)) {
            $grp[$key] = @{
                File = [string]$ev.File; Lbl = $lbl; Bad = 0
                Tot = (New-Object System.Collections.ArrayList)
                P1 = (New-Object System.Collections.ArrayList); P2 = (New-Object System.Collections.ArrayList)
                P3 = (New-Object System.Collections.ArrayList); P4 = (New-Object System.Collections.ArrayList)
            }
        }
        $g = $grp[$key]
        [void]$g.Tot.Add([double]$ev.DurMs)
        [void]$g.P1.Add([double]$ev.P1)
        [void]$g.P2.Add([double]$ev.P2)
        [void]$g.P3.Add([double]$ev.P3)
        [void]$g.P4.Add([double]$ev.P4)
        if ($ev.Bad) { $g.Bad = [int]$g.Bad + 1 }
    }
    foreach ($key in ($grp.Keys | Sort-Object)) {
        $g = $grp[$key]
        $n = [int]$g.Tot.Count
        $row = @([string]$g.File, [string]$bk, [string]$g.Lbl, $n)
        $lists = @($g.Tot, $g.P1, $g.P2, $g.P3, $g.P4)
        foreach ($lst in $lists) {
            $st3 = Get-Stat3 $lst
            if ([double]$st3[1] -le 0.5) { $row += @('/', '/', '/') }
            else { $row += @([double][math]::Round([double]$st3[0], 1), [double][math]::Round([double]$st3[1], 1), [double][math]::Round([double]$st3[2], 1)) }
        }
        $sumAvg = 0.0
        foreach ($q in @(1, 2, 3, 4)) {
            $st4 = Get-Stat3 $lists[$q]
            $sumAvg += [double]$st4[0]
        }
        $chk = 'OK'
        if ([int]$g.Bad -gt 0) { $chk = '不符(' + [string]$g.Bad + '/' + [string]$n + ')' }
        $row += @([double][math]::Round($sumAvg, 1), $chk)
        Add-SheetRow -Sheet $shS -Bold $false -Values $row
    }
}
Close-SheetXml -Sheet $shS

# ---------------- sheet4 状态分段 ----------------
$sh4 = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(8, 24, 13, 13, 11, 9, 18, 10, 10)
Add-SheetRow -Sheet $sh4 -Bold $true -Values @('桥', '文件', '起始(s)', '结束(s)', '持续(ms)', '状态值', '含义', '当前档', '目标档')
$sheetNo++
foreach ($bk in @('中桥', '后桥')) {
    foreach ($sg in $stateSegs[$bk]) {
        $d = ([double]$sg.T1 - [double]$sg.T0) * 1000.0
        $gS = Get-GearLabel ([string]$sg.Sched) 'Ord'
        $gC = Get-GearLabel ([string]$sg.Cur) 'Ord'
        Add-SheetRow -Sheet $sh4 -Bold $false -Values @(
            [string]$bk, [string]$sg.File,
            [double][math]::Round([double]$sg.T0, 6), [double][math]::Round([double]$sg.T1, 6),
            [double][math]::Round($d, 1), [string]$sg.Val,
            (Get-StateText ([string]$sg.Val)), $gC, $gS
        )
    }
}
Close-SheetXml -Sheet $sh4

# ---------------- sheet5 文件清单 ----------------
$shF = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(30, 10, 13, 13, 12, 10, 10, 10)
Add-SheetRow -Sheet $shF -Bold $true -Values @('文件', '行数', '起始(s)', '结束(s)', '时长(s)', '编码', '分隔符', '转写')
$sheetNo++
foreach ($f2 in $fileInfo) {
    Add-SheetRow -Sheet $shF -Bold $false -Values @(
        [string]$f2.Name, [int]$f2.Rows,
        [double][math]::Round([double]$f2.T0, 3), [double][math]::Round([double]$f2.T1, 3),
        [double][math]::Round(([double]$f2.T1 - [double]$f2.T0), 3),
        [string]$f2.Enc, [string]$f2.Delim, [string]$f2.Trans
    )
}
Close-SheetXml -Sheet $shF

# ---------------- sheet6 数据校验 ----------------
$shX = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(6, 30, 16, 24, 60)
Add-SheetRow -Sheet $shX -Bold $true -Values @('', '项目', '值', '', '')
$unkTxt = ''
if ($script:UnknownStates.Count -gt 0) { $unkTxt = (($script:UnknownStates.Keys | Sort-Object) -join ',') }

$sum = New-Object System.Collections.ArrayList
[void]$sum.Add(@('文件数', [string]$fileInfo.Count))
[void]$sum.Add(@('累计数据行数', [string]$nTotalRows))
[void]$sum.Add(@('中桥换挡事件', [string]$gearEvents['中桥'].Count))
[void]$sum.Add(@('后桥换挡事件', [string]$gearEvents['后桥'].Count))
[void]$sum.Add(@('档位值无法解析(次)', [string]$badGear))
[void]$sum.Add(@('未识别状态值', $unkTxt))
# 档位标注可用性自检（状态驱动下，事件不依赖档位；这里只检查标注质量）
$evTotal = 0; $evFromOk = 0; $evToOk = 0
foreach ($bk2 in @('中桥','后桥')) {
    foreach ($ev2 in $gearEvents[$bk2]) {
        $evTotal++
        if (([string]$ev2.FromName) -ne '' -and ([string]$ev2.FromName) -ne '?') { $evFromOk++ }
        if (([string]$ev2.ToName) -ne '' -and ([string]$ev2.ToName) -ne '?') { $evToOk++ }
    }
}
[void]$sum.Add(@('事件总数', [string]$evTotal))
[void]$sum.Add(@('当前档标注成功(事件)', [string]$evFromOk))
[void]$sum.Add(@('目标档标注成功(事件)', [string]$evToOk))
[void]$sum.Add(@('档位标注可用性', $(if ($evTotal -eq 0) { '无事件' } elseif ($evToOk -eq $evTotal) { '全部可用' } elseif ($evToOk -eq 0) { '目标档全部缺失（仅影响标注，不影响事件）' } else { '部分缺失' })))

[void]$sum.Add(@('未完成事件(目标档未追上)', [string]$ck.Unfinished))
[void]$sum.Add(@('事件过短(<MinShiftMs)', [string]$ck.Short))
[void]$sum.Add(@('阶段顺序异常', [string]$ck.OrderBad))
[void]$sum.Add(@('到空档却没有摘档', [string]$ck.ToN_NoDis))
[void]$sum.Add(@('到空档却有调速', [string]$ck.ToN_HasSpd))
[void]$sum.Add(@('到空档却有进档', [string]$ck.ToN_HasEng))
[void]$sum.Add(@('从空档出发却有摘档', [string]$ck.FromN_HasDis))
[void]$sum.Add(@('从空档出发缺调速', [string]$ck.FromN_NoSpd))
[void]$sum.Add(@('从空档出发缺进档', [string]$ck.FromN_NoEng))
[void]$sum.Add(@('档位互换缺阶段', [string]$ck.Swap_Missing))
[void]$sum.Add(@('阶段合计超过事件时长', [string]$ck.PhaseSumBad))
[void]$sum.Add(@('未归属时间>300ms', [string]$ck.Unassign))
[void]$sum.Add(@('异常短阶段(条)', [string]$ck.TinyPhase))
[void]$sum.Add(@('中桥 档位事件数', [string]$gearEvents['中桥'].Count))
[void]$sum.Add(@('中桥 状态序列数', [string]$script:StCount['中桥']))
[void]$sum.Add(@('中桥 差值(档位-状态)', [string]($gearEvents['中桥'].Count - [int]$script:StCount['中桥'])))
[void]$sum.Add(@('后桥 档位事件数', [string]$gearEvents['后桥'].Count))
[void]$sum.Add(@('后桥 状态序列数', [string]$script:StCount['后桥']))
[void]$sum.Add(@('后桥 差值(档位-状态)', [string]($gearEvents['后桥'].Count - [int]$script:StCount['后桥'])))
foreach ($s in $sum) { Add-SheetRow -Sheet $shX -Bold $false -Values @('', [string]$s[0], [string]$s[1], '', '') }

# ---- 未定义取值明细 ----
Add-SheetRow -Sheet $shX -Bold $false -Values @('')
Add-SheetRow -Sheet $shX -Bold $true -Values @('', '未定义取值明细（已忽略该采样，不打断事件跟踪）', '', '', '')
Add-SheetRow -Sheet $shX -Bold $true -Values @('', '信号', '原始值', '采样数', '处理方式')
$brN = 0
foreach ($k in ($script:BadRaw.Keys | Sort-Object)) {
    $b = $script:BadRaw[$k]
    $brN++
    $how = '未在 ' + $(if ([string]$b.Kind -eq '目标档') { 'ReqdMap' } else { 'CurrMap' }) + ' 中定义，已跳过该采样'
    Add-SheetRow -Sheet $shX -Bold $false -Values @('', [string]$b.Sig, [string]$b.Val, [string]$b.Cnt, $how)
}
foreach ($uv in ($script:UnknownStates.Keys | Sort-Object)) {
    $brN++
    Add-SheetRow -Sheet $shX -Bold $false -Values @('', $Cfg.ColStateM, [string]$uv, '', '未在 value_map.csv 中定义，按「未知」处理')
}
if ($brN -eq 0) { Add-SheetRow -Sheet $shX -Bold $false -Values @('', '（无未定义取值）', '', '', '') }

Add-SheetRow -Sheet $shX -Bold $false -Values @('')
Add-SheetRow -Sheet $shX -Bold $true -Values @('序号', '文件', '起始(s)', '问题类型', '说明')
$bn = 0
foreach ($b in $badList) {
    $bn++
    if ($bn -gt 500) { break }
    Add-SheetRow -Sheet $shX -Bold $false -Values @([int]$bn, [string]$b[0], [double][math]::Round([double]$b[1], 6), [string]$b[2], [string]$b[3])
}
if ($badList.Count -eq 0) { Add-SheetRow -Sheet $shX -Bold $false -Values @('', '未发现异常，数据自洽', '', '', '') }
Close-SheetXml -Sheet $shX

Close-Book $pkg
Exit-Phase

# ============================================================================
#  五、清理临时明文
# ============================================================================
if (-not $KeepTemp) {
    foreach ($tp in $tempFiles) {
        try { if (Test-Path -LiteralPath $tp) { Remove-Item -LiteralPath $tp -Force -ErrorAction SilentlyContinue } } catch { }
    }
}
else {
    foreach ($tp in $tempFiles) { Write-Log ('保留明文: ' + $tp) }
}

# ============================================================================
#  六、摘要
# ============================================================================
$outInfo = New-Object System.IO.FileInfo -ArgumentList $OutFile
Write-Host ''
Write-Host '============================================================' -ForegroundColor Green
Write-Host ('  运行成功  ' + $fileInfo.Count + ' 个文件 / ' + $nTotalRows + ' 行') -ForegroundColor Green
Write-Host ('  中桥换挡: ' + $gearEvents['中桥'].Count + ' 次    后桥换挡: ' + $gearEvents['后桥'].Count + ' 次') -ForegroundColor Green
Write-Host ('  输出: ' + $OutFile + '  (' + $outInfo.Length + ' bytes)') -ForegroundColor Green
Write-Host ('  日志: ' + $script:LogPath) -ForegroundColor Green

$badTotal = $badList.Count
if ($badTotal -eq 0) {
    Write-Host '  数据校验: 通过（无顺序异常、无阶段缺失、无物理矛盾）' -ForegroundColor Green
}
else {
    Write-Host ('  数据校验: ' + $badTotal + ' 条问题  → 详见「数据校验」sheet') -ForegroundColor Red
    Write-Host ('    顺序异常 ' + $ck.OrderBad + ' / 到空档有调速 ' + $ck.ToN_HasSpd + ' / 到空档有进档 ' + $ck.ToN_HasEng +
                ' / 空档出发有摘档 ' + $ck.FromN_HasDis + ' / 空档出发缺调速 ' + $ck.FromN_NoSpd +
                ' / 空档出发缺进档 ' + $ck.FromN_NoEng + ' / 档位互换缺阶段 ' + $ck.Swap_Missing) -ForegroundColor Red
}

$statTxt = New-Object System.Collections.ArrayList
foreach ($bk in @('中桥', '后桥')) {
    $tot = New-Object System.Collections.ArrayList
    $d2 = New-Object System.Collections.ArrayList
    $d3 = New-Object System.Collections.ArrayList
    $d4 = New-Object System.Collections.ArrayList
    foreach ($ev in $gearEvents[$bk]) {
        [void]$tot.Add([double]$ev.DurMs)
        if ([double]$ev.P2 -gt 0.5) { [void]$d2.Add([double]$ev.P2) }
        if ([double]$ev.P3 -gt 0.5) { [void]$d3.Add([double]$ev.P3) }
        if ([double]$ev.P4 -gt 0.5) { [void]$d4.Add([double]$ev.P4) }
    }
    $s1 = Get-Stat3 $tot; $s2 = Get-Stat3 $d2; $s3 = Get-Stat3 $d3; $s4 = Get-Stat3 $d4
    Write-Host ('  ' + $bk + ' 平均(ms): 时长 ' + [math]::Round([double]$s1[0], 0) +
                ' / 摘档 ' + [math]::Round([double]$s2[0], 0) +
                ' / 调速 ' + [math]::Round([double]$s3[0], 0) +
                ' / 进档 ' + [math]::Round([double]$s4[0], 0)) -ForegroundColor DarkCyan
}
Write-Host '============================================================' -ForegroundColor Green
Write-Host ''
exit 0
