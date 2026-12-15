# ============================================================================
#  40D 电驱桥换挡事件统计（第一阶段：只用 时间 + 目标档 + 当前档）
#  说明：角度信号本阶段不参与判定
# ============================================================================
param(
    [string]$InFile = '',
    [string]$OutFile = '',
    [string]$LogFile = '',
    [double]$EventGap = 0.5,
    [double]$MinShiftMs = 30,
    [string]$SummaryFile = '',
    [string]$GearMap = '',
    [switch]$NoProgress,
    [switch]$FunctionsOnly
)

$ErrorActionPreference = 'Stop'
$script:Ver = '2026-12-14.1716'
$script:LogPath = ''
$script:Phase = 'INIT'
$script:Progress = 0
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

# xlsx 直写依赖 .NET 压缩程序集（PowerShell 5.1 需要显式加载）
try { Add-Type -AssemblyName System.IO.Compression -ErrorAction SilentlyContinue } catch { }
try { Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue } catch { }

function Write-Log {
    param([string]$Msg, [string]$Level = 'INFO')
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss.fff')
    $line = '[' + $ts + '] [' + $Level.PadRight(5) + '] [' + $script:Phase.PadRight(12) + '] ' + $Msg
    Write-Host $line
    if ($script:LogPath -ne '') { try { [System.IO.File]::AppendAllText($script:LogPath, $line + "`r`n", $utf8NoBom) } catch { } }
}

function Enter-Phase { param([string]$Name) $script:Phase = $Name; Write-Log ('>> ' + $Name) }
function Exit-Phase { param([string]$Note = '') if ($Note -ne '') { Write-Log ('<< ' + $script:Phase + ' ' + $Note) } else { Write-Log ('<< ' + $script:Phase) } }

function Fail {
    param([string]$Msg)
    Write-Log ($Msg) 'ERROR'
    throw $Msg
}

function Write-Prog {
    param([string]$Msg)
    if ($NoProgress) { return }
    Write-Host ('  ' + $Msg) -NoNewline
    Write-Host ("`r")
}

function Write-ProgDone {
    if ($NoProgress) { return }
    try { Write-Host '' } catch { }
}

# ---------------- xlsx 直写（复用旧脚本实现） ----------------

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


function Invoke-ExcelTranscribe {
    param([string]$InPath, [string]$OutPath)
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
    Dim eN As Long, eD As String
    eN = Err.Number
    eD = Err.Description
    On Error Resume Next
    Close
    If Not st Is Nothing Then st.Close
    Set st = Nothing
    CopyPlain = "ERR " & CStr(eN) & " " & eD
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

        if (Test-Path -LiteralPath $OutPath) { Remove-Item -LiteralPath $OutPath -Force -ErrorAction SilentlyContinue }

        Write-Prog ('Excel 转写中（约 10~60 秒，请勿关闭 Excel 窗口）...')
        $swT = [System.Diagnostics.Stopwatch]::StartNew()
        $res = ''
        try {
            $res = [string]$xl.Run('SigStats.CopyPlain', ($InPath + '|' + $OutPath))
        } catch {
            try {
                $t = $xl.GetType()
                $res = [string]$t.InvokeMember('Run', [System.Reflection.BindingFlags]::InvokeMethod, $null, $xl, @('SigStats.CopyPlain', ($InPath + '|' + $OutPath)))
            } catch { Fail ('调用 VBA 转写失败：' + $_.Exception.Message) }
        }
        $swT.Stop()
        Write-Log ('VBA 返回: ' + $res + '  墙钟=' + [math]::Round($swT.Elapsed.TotalSeconds, 2) + 's')

        if ($res -notmatch '^OK') { Fail ('VBA 转写失败: ' + $res) }
        if (-not (Test-Path -LiteralPath $OutPath)) { Fail ('转写后没有生成明文文件: ' + $OutPath) }

        $plainInfo = New-Object System.IO.FileInfo -ArgumentList $OutPath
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
        $fs = [System.IO.File]::Open($OutPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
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

        $sourcePath = $OutPath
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
    return $OutPath
}





# ============================================================================
#  一、文件与路径
# ============================================================================
Enter-Phase 'INIT'

# ---- 参数断言：类型/范围不符合预期立即抛错并写日志 ----
function Assert-Params {
    if ([double]$Cfg.EventGap -lt 0)   { throw ('EventGap 不能为负: ' + $Cfg.EventGap) }
    if ([double]$Cfg.StatePad -lt 0)   { throw ('StatePad 不能为负: ' + $Cfg.StatePad) }
    if ([double]$Cfg.MinShiftMs -lt 0) { throw ('MinShiftMs 不能为负: ' + $Cfg.MinShiftMs) }
    if ([double]$Cfg.MinPhaseMs -lt 0) { throw ('MinPhaseMs 不能为负: ' + $Cfg.MinPhaseMs) }
    if ([double]$Cfg.StatePad -gt 5)   { throw ('StatePad 过大(>5s)，请检查: ' + $Cfg.StatePad) }
    if ($OutFile -eq '')    { throw 'OutFile 为空' }
    $dir = Split-Path -Parent $OutFile
    if ($dir -ne '' -and -not (Test-Path -LiteralPath $dir)) { throw ('输出目录不存在: ' + $dir) }
    if ($InFile -ne '' -and -not (Test-Path -LiteralPath $InFile)) { throw ('输入文件不存在: ' + $InFile) }
}

if ($LogFile -eq '') { $LogFile = Join-Path $PSScriptRoot 'signal_stats_40d.log' }
$script:LogPath = $LogFile
try { [System.IO.File]::WriteAllText($LogFile, '', $utf8NoBom) } catch { }
Write-Log '========== 40D 换挡统计（档位信号为主） =========='
Write-Log ('版本: ' + $script:Ver + '   PowerShell ' + $PSVersionTable.PSVersion.ToString())
Write-Log ('脚本目录 : ' + $PSScriptRoot)

if ([string]::IsNullOrWhiteSpace($OutFile)) { $OutFile = Join-Path $PSScriptRoot '换挡统计.xlsx' }

$files = @()
if ($InFile -ne '') { $files = @((Resolve-Path -LiteralPath $InFile).Path) }
else {
    $files = @(Get-ChildItem -LiteralPath $PSScriptRoot -File -ErrorAction SilentlyContinue |
               Where-Object {
                   $_.Name -match '\.(csv|ascii|txt)$' -and
                   $_.Name -notlike '*_plain*' -and
                   $_.Name -notlike 'sample_*' -and
                   $_.Name -notlike 'gear_map*' -and
                   $_.Name -notlike 'config*' -and
                   $_.Name -notlike 'scenario_*'
               } |
               Sort-Object Name | ForEach-Object { $_.FullName })
}
if ($files.Count -eq 0 -and -not $FunctionsOnly) { Fail '当前目录下没有 csv / ascii 文件' }
Write-Log ('待处理文件 : ' + $files.Count + ' 个')
foreach ($f in $files) { Write-Log ('  ' + [System.IO.Path]::GetFileName($f)) }
Exit-Phase

# ---- 状态名（M=2轴, S=4轴） ----
# ---- 配置（config.psd1）：所有阈值、状态映射、换挡规则都在这里 ----
$Cfg = @{
    EventGap = 0.5; StatePad = 0.2; MinShiftMs = 30; MinPhaseMs = 20
    StateMap = @{
        '0'='不动作'; '2'='2轴进档'; '3'='2轴摘档'; '4'='2轴进档失败'; '5'='2轴调速'; '6'='2轴摘档失败'; '7'='2轴卸扭'
        '10'='4轴调速'; '11'='4轴进档'; '12'='4轴进档失败'; '19'='4轴(19未用)'; '20'='4轴卸扭'; '21'='4轴摘档'
    }
    Axis2 = @('2','3','4','5','6','7')
    Axis4 = @('10','11','12','19','20','21')
    FailSet = @('4','12')
    GearTable = @{ '0'='1,0'; '1'='1,2'; '2'='1,1'; '3'='2,2'; '4'='2,1' }
    JumpAxes = 2
    ColTime = 'time'; ColState = 'GearShiftState'; ColStateR = '_CV'
    ColSchedM = 'Mtr1ScheduledGear'; ColSchedR = 'Mtr2ScheduledGear'
    ColCurM = 'CurrentGear_[0]'; ColCurR = 'CurrentGear_[1]'
}
# 纯文本配置：键 = 值；写错只影响那一行
$cfgPath = Join-Path $PSScriptRoot 'config.txt'
if (Test-Path -LiteralPath $cfgPath) {
    $cfgLines = $null
    try {
        $cfgLines = [System.IO.File]::ReadAllLines($cfgPath, (New-Object System.Text.UTF8Encoding($false)))
        foreach ($q in $cfgLines) { if ($q -match '\uFFFD') { $cfgLines = $null; break } }
    } catch { }
    if ($null -eq $cfgLines) { $cfgLines = [System.IO.File]::ReadAllLines($cfgPath, [System.Text.Encoding]::GetEncoding(936)) }

    $badCfg = 0
    $ln = 0
    foreach ($raw in $cfgLines) {
        $ln++
        $line = $raw.Trim()
        if ($line -eq '' -or $line.StartsWith('#')) { continue }
        $eq = $line.IndexOf('=')
        if ($eq -lt 1) { $badCfg++; Write-Log ('  配置第 ' + $ln + ' 行格式不对，已忽略: ' + $line) 'WARN'; continue }
        $key = $line.Substring(0, $eq).Trim()
        $val = $line.Substring($eq + 1).Trim()

        if ($key.StartsWith('StateMap.')) {
            $Cfg.StateMap[$key.Substring(9)] = $val
        } elseif ($key.StartsWith('GearTable.')) {
            $Cfg.GearTable[$key.Substring(10)] = $val
        } elseif ($key -eq 'Axis2' -or $key -eq 'Axis4' -or $key -eq 'FailSet') {
            $Cfg[$key] = @($val -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })
        } elseif ($key -match '^(EventGap|StatePad|MinShiftMs|MinPhaseMs)$') {
            $d = 0.0
            if ([double]::TryParse($val, [System.Globalization.NumberStyles]::Float, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$d)) { $Cfg[$key] = $d }
            else { $badCfg++; Write-Log ('  配置 ' + $key + ' 不是数字，已忽略: ' + $val) 'WARN' }
        } elseif ($key -match '^Col[A-Za-z]+$') {
            $Cfg[$key] = $val
        } else {
            $badCfg++
            Write-Log ('  未知配置项，已忽略: ' + $key) 'WARN'
        }
    }
    # 配置断言
    foreach ($gk in $Cfg.GearTable.Keys) {
        $gv = [string]$Cfg.GearTable[$gk]
        $gp = $gv.Split(',')
        if ($gp.Length -ne 2) { throw ('GearTable.' + $gk + ' 格式应为 "4轴位置,2轴位置"，实际: ' + $gv) }
        foreach ($gx in $gp) { if ($gx.Trim() -notin @('0','1','2')) { throw ('GearTable.' + $gk + ' 位置值只能是 0/1/2，实际: ' + $gx) } }
    }
    if ($Cfg.StateMap.Count -eq 0) { throw 'StateMap 为空，至少需要一个状态映射' }
    Write-Log ('已加载配置: ' + $cfgPath + '  (问题行 ' + $badCfg + ' 处)')
    if ($Cfg.GearTable.Count -gt 0) {
        $gtTxt = ($Cfg.GearTable.Keys | Sort-Object | ForEach-Object { [string]$_ + '=' + [string]$Cfg.GearTable[$_] }) -join '  '
        Write-Log ('档位表: ' + $gtTxt)
    } else {
        Write-Log '配置里没有 GearTable，将退回旧规则（跳档按两轴）' 'WARN'
    }
} else {
    Write-Log '未找到 config.txt，使用内置默认值' 'WARN'
}

# 命令行参数优先于配置
if ($PSBoundParameters.ContainsKey('EventGap'))   { $Cfg.EventGap = $EventGap }
if ($PSBoundParameters.ContainsKey('MinShiftMs')) { $Cfg.MinShiftMs = $MinShiftMs }

$StateMap  = $Cfg.StateMap
$Axis2     = $Cfg.Axis2
$Axis4     = $Cfg.Axis4
$FailSet   = $Cfg.FailSet
$EventGap  = [double]$Cfg.EventGap
$MinShiftMs = [double]$Cfg.MinShiftMs

try { Assert-Params } catch {
    Write-Log ('参数校验失败: ' + $_.Exception.Message) 'ERROR'
    throw
}

function Get-GearTextByOrd {
    param([int]$Ord)
    foreach ($k in $script:GearOrdMap.Keys) {
        if ([int]$script:GearOrdMap[$k] -eq $Ord) {
            if ($script:GearNameMap.ContainsKey($k)) { return [string]$script:GearNameMap[$k] }
        }
    }
    return ('序号' + [string]$Ord)
}
function Get-PosText {
    param([string]$V)
    if ($V -eq '0') { return '中' }
    if ($V -eq '1') { return '高' }
    if ($V -eq '2') { return '低' }
    return $V
}
function Get-StateText { param([string]$V) if ($StateMap.ContainsKey($V)) { return $StateMap[$V] } return ('未知(' + $V + ')') }

function Get-GearNo {
    # 返回"档序号"：空档=0，1档=1…4档=4，P/R/未定义=-1；无法识别返回 -1
    param([string]$V)
    $t = $V.Trim().Trim('"')
    if ($t -eq '') { return -1 }
    $n = 0
    if ([int]::TryParse($t, [ref]$n)) {
        if ($script:GearOrdMap.ContainsKey($n)) { return [int]$script:GearOrdMap[$n] }
        return $n
    }
    if ($t -match 'UndefinedGear') { return -1 }
    if ($t -match 'ParkGear')      { return -1 }
    if ($t -match 'ReverseGear')   { return -1 }
    if ($t -match 'NeutralGear')   { return 0 }
    if ($t -match 'NoShift')       { return 0 }
    if ($t -match 'FirstGear')     { return 1 }
    if ($t -match 'SecondGear')    { return 2 }
    if ($t -match 'ThirdGear')     { return 3 }
    if ($t -match 'FourthGear')    { return 4 }
    return -1
}
function Get-GearText {
    param([int]$G)
    if ($G -lt 0) { return '未知' }
    if ($script:GearNameMap.ContainsKey($G)) { return [string]$script:GearNameMap[$G] }
    if ($G -eq 0) { return '空档' }
    return ('原始值' + [string]$G)
}


# ---- 档位映射（值,名称,档序号）----
#   档序号用于"差几档"：空档=0，1档=1…4档=4，P/R/未定义=-1
$script:GearNameMap = @{}
$script:GearOrdMap  = @{}
$mapPath = $GearMap
if ($mapPath -eq '') { $mapPath = Join-Path $PSScriptRoot 'gear_map.csv' }
if (Test-Path -LiteralPath $mapPath) {
    $ml = $null
    try {
        $ml = [System.IO.File]::ReadAllLines($mapPath, (New-Object System.Text.UTF8Encoding($false)))
        foreach ($q in $ml) { if ($q -match '\uFFFD') { $ml = $null; break } }
    } catch { }
    if ($null -eq $ml) { $ml = [System.IO.File]::ReadAllLines($mapPath, [System.Text.Encoding]::GetEncoding(936)) }
    foreach ($mline in $ml) {
        $t3 = $mline.Trim()
        if ($t3 -eq '' -or $t3.StartsWith('#')) { continue }
        $c3 = $t3.Split(',')
        if ($c3.Length -lt 2) { continue }
        $k3 = 0
        if (-not [int]::TryParse($c3[0].Trim(), [ref]$k3)) { continue }
        $script:GearNameMap[$k3] = $c3[1].Trim()
        $o3 = 0
        if ($c3.Length -ge 3 -and [int]::TryParse($c3[2].Trim(), [ref]$o3)) { $script:GearOrdMap[$k3] = $o3 }
        else { $script:GearOrdMap[$k3] = $k3 }
    }
    if ($script:GearNameMap.Count -gt 0) { Write-Log ('已加载档位映射: ' + $script:GearNameMap.Count + ' 项') }
} else {
    Write-Log '未找到 gear_map.csv，档位将显示为原始值' 'WARN'
}

# 原始档位值（字符串）-> 档序号；无法识别返回 -1
function Get-GearOrdStr {
    param([string]$V)
    $t = $V.Trim().Trim('"')
    if ($t -eq '') { return -1 }
    $n = 0
    if ([int]::TryParse($t, [ref]$n)) {
        if ($script:GearOrdMap.ContainsKey($n)) { return [int]$script:GearOrdMap[$n] }
        return $n
    }
    if ($t -match 'UndefinedGear') { return -1 }
    if ($t -match 'ParkGear')      { return -1 }
    if ($t -match 'ReverseGear')   { return -1 }
    if ($t -match 'NeutralGear')   { return 0 }
    if ($t -match 'FirstGear')     { return 1 }
    if ($t -match 'SecondGear')    { return 2 }
    if ($t -match 'ThirdGear')     { return 3 }
    if ($t -match 'FourthGear')    { return 4 }
    return -1
}

# 原始档位值（字符串）-> 显示名
function Get-GearTextStr {
    param([string]$V)
    $t = $V.Trim().Trim('"')
    if ($t -eq '') { return '未知' }
    $n = 0
    if ([int]::TryParse($t, [ref]$n)) {
        if ($script:GearNameMap.ContainsKey($n)) { return [string]$script:GearNameMap[$n] }
        if ($n -eq 0) { return '空档' }
        return ('原始值' + $t)
    }
    if ($t -match 'NeutralGear') { return '空档' }
    if ($t -match 'NoShift')     { return '空档' }
    if ($t -match 'FirstGear')   { return '1档' }
    if ($t -match 'SecondGear')  { return '2档' }
    if ($t -match 'ThirdGear')   { return '3档' }
    if ($t -match 'FourthGear')  { return '4档' }
    return $t
}

# 单元测试：函数已全部定义，到此为止
if ($FunctionsOnly) { return }


# ============================================================================
#  C# 解析内核：逐行热循环，避免 PowerShell 解释执行开销
# ============================================================================
$coreSrc = @'
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;

public class Ev40 { public string File; public double T0; public double T1; public bool HasT1; public string From; public string To; public bool Done; }
public class Seg40 { public string File; public double T0; public double T1; public string Val; public string Sched; public string Cur; }
public class Res40 {
    public List<Ev40> EvM = new List<Ev40>(); public List<Ev40> EvR = new List<Ev40>();
    public List<Seg40> SegM = new List<Seg40>(); public List<Seg40> SegR = new List<Seg40>();
    public int Rows; public int BadGear; public int StM; public int StR;
    public double TFirst = double.NaN; public double TLast = double.NaN;
}
public class Tk40 {
    public string SchedPrev = ""; public string CurPrevS = ""; public string PendSched = ""; public string FromGear = "";
    public Ev40 Ev = null; public string EvFinal = "";
    public string StPrev = null; public double StT0; public string StSched = ""; public string StCur = "";
    public string StPhase = "IDLE"; public double StZeroStart; public int StCount;
}
public static class Core40 {
    static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
    static bool In(string[] a, string v) { if (v == null) return false; for (int i=0;i<a.Length;i++) if (a[i]==v) return true; return false; }
    static string Clean(string s) {
        if (s == null) return "";
        int n = s.Length;
        if (n == 0) return s;
        int a = 0, b = n - 1;
        while (a <= b && char.IsWhiteSpace(s[a])) a++;
        while (b >= a && char.IsWhiteSpace(s[b])) b--;
        while (a <= b && s[a] == '"') a++;
        while (b >= a && s[b] == '"') b--;
        if (a > b) return "";
        if (a == 0 && b == n - 1) return s;
        return s.Substring(a, b - a + 1);
    }
    static void PickCols(string line, char delim, bool[] want, string[] tok) {
        for (int w = 0; w < want.Length; w++) if (want[w]) tok[w] = null;
        int col = 0, start = 0, len = line.Length;
        for (int i = 0; i <= len; i++) {
            if (i == len || line[i] == delim) {
                if (col < want.Length && want[col]) tok[col] = line.Substring(start, i - start);
                col++; start = i + 1;
            }
        }
    }
    static int Ord(string s, Dictionary<string,int> map) {
        if (s == null) return -1;
        string t = Clean(s);
        int n;
        if (int.TryParse(t, out n)) { if (map.ContainsKey(n.ToString())) return map[n.ToString()]; return n; }
        if (t.IndexOf("NeutralGear", StringComparison.OrdinalIgnoreCase) >= 0) return 0;
        if (t.IndexOf("NoShift", StringComparison.OrdinalIgnoreCase) >= 0) return 0;
        if (t.IndexOf("FirstGear", StringComparison.OrdinalIgnoreCase) >= 0) return 1;
        if (t.IndexOf("SecondGear", StringComparison.OrdinalIgnoreCase) >= 0) return 2;
        if (t.IndexOf("ThirdGear", StringComparison.OrdinalIgnoreCase) >= 0) return 3;
        if (t.IndexOf("FourthGear", StringComparison.OrdinalIgnoreCase) >= 0) return 4;
        return -1;
    }
    static void CloseEv(List<Ev40> evs, Tk40 t, double ts) {
        if (t.Ev == null) return;
        t.Ev.T1 = ts; t.Ev.HasT1 = true; t.Ev.Done = true;
        evs.Add(t.Ev); t.FromGear = t.Ev.To; t.Ev = null; t.EvFinal = "";
    }
    static void OpenEv(Tk40 t, string to, double ts, string file, string sv, Dictionary<string,int> map) {
        string from = t.FromGear; if (from == "") from = t.CurPrevS;
        t.Ev = new Ev40(); t.Ev.File = file; t.Ev.T0 = ts; t.Ev.T1 = 0; t.Ev.HasT1 = false;
        t.Ev.From = from; t.Ev.To = to; t.Ev.Done = false;
        t.EvFinal = "";
        if (sv == "2" || sv == "11") t.EvFinal = sv;
        else if (Ord(to, map) == 0 && (sv == "3" || sv == "21")) t.EvFinal = sv;
    }
    static void Process(Res40 r, List<Ev40> evs, List<Seg40> segs, Tk40 t, string[] tok,
        int cSt, int cSc, int cCu, double ts, string file, string[] stable, string[] ax2, string[] ax4,
        Dictionary<string,int> map, double eventGap)
    {
        string schS = (cSc >= 0 && tok.Length > cSc) ? Clean(tok[cSc]) : "";
        string curS = (cCu >= 0 && tok.Length > cCu) ? Clean(tok[cCu]) : "";
        string sv = (cSt >= 0 && tok.Length > cSt) ? Clean(tok[cSt]) : "";
        string oldSt = t.StPrev;
        bool stChanged = (oldSt != null && sv != oldSt);
        if (sv != "") {
            string segSched = In(stable, schS) ? schS : (t.SchedPrev != "" ? t.SchedPrev : schS);
            string segCur = In(stable, curS) ? curS : (t.CurPrevS != "" ? t.CurPrevS : curS);
            if (t.StPrev == null) { t.StPrev = sv; t.StT0 = ts; t.StSched = segSched; t.StCur = segCur; }
            else if (sv != t.StPrev) {
                Seg40 sg = new Seg40(); sg.File = file; sg.T0 = t.StT0; sg.T1 = ts;
                sg.Val = t.StPrev; sg.Sched = t.StSched; sg.Cur = t.StCur; segs.Add(sg);
                t.StPrev = sv; t.StT0 = ts; t.StSched = segSched; t.StCur = segCur;
            }
            if (t.Ev != null && stChanged) {
                if (sv == "2" || sv == "11") t.EvFinal = sv;
                else if (Ord(t.Ev.To, map) == 0 && (sv == "3" || sv == "21")) t.EvFinal = sv;
                if (t.EvFinal != "") {
                    bool cross = (In(ax4, oldSt) && In(ax2, sv)) || (In(ax2, oldSt) && In(ax4, sv));
                    if (cross) t.EvFinal = "";
                    else if (oldSt == t.EvFinal) {
                        CloseEv(evs, t, ts);
                        if (t.PendSched != "") {
                            string p = t.PendSched; t.PendSched = "";
                            OpenEv(t, p, ts, file, sv, map); t.SchedPrev = p;
                        }
                    }
                }
            }
            if (t.StPhase == "IDLE") { if (sv != "0") { t.StPhase = "ACTIVE"; t.StZeroStart = 0; } }
            else { if (sv != "0") t.StZeroStart = 0; else { if (t.StZeroStart == 0) t.StZeroStart = ts; if ((ts - t.StZeroStart) > eventGap) { t.StCount++; t.StPhase = "IDLE"; t.StZeroStart = 0; } } }
        }
        if (schS != "" && curS != "") {
            bool schStable = In(stable, schS), curStable = In(stable, curS);
            if (!schStable || !curStable) r.BadGear++;
            if (curStable) t.CurPrevS = curS;
            if (schStable) {
                if (t.SchedPrev == "") { t.SchedPrev = schS; t.FromGear = (t.CurPrevS != "" ? t.CurPrevS : schS); }
                else if (schS != t.SchedPrev) {
                    bool busyFinal = (t.Ev != null && t.EvFinal != "");
                    if (busyFinal) t.PendSched = schS;
                    else {
                        if (t.Ev != null) { evs.Add(t.Ev); t.FromGear = t.Ev.To; t.Ev = null; t.EvFinal = ""; }
                        OpenEv(t, schS, ts, file, sv, map); t.SchedPrev = schS;
                    }
                }
            }
            if (t.Ev != null && cSt < 0 && curS == t.Ev.To) CloseEv(evs, t, ts);
        }
    }
    static void Finish(List<Ev40> evs, List<Seg40> segs, Tk40 t, double lastTs, string file) {
        if (t.Ev != null) { if (!t.Ev.HasT1) { t.Ev.T1 = lastTs; t.Ev.HasT1 = true; } evs.Add(t.Ev); t.Ev = null; }
        if (t.StPhase == "ACTIVE") t.StCount++;
        if (t.StPrev != null) { Seg40 sg = new Seg40(); sg.File = file; sg.T0 = t.StT0; sg.T1 = lastTs; sg.Val = t.StPrev; sg.Sched = t.StSched; sg.Cur = t.StCur; segs.Add(sg); }
    }
    public static Res40 Run(string path, Encoding enc, int skip, char delim, int cTime,
        int cStateM, int cSchedM, int cCurM, int cStateR, int cSchedR, int cCurR,
        string file, double eventGap, string[] stable, string[] ax2, string[] ax4, Dictionary<string,int> map)
    {
        Res40 r = new Res40(); Tk40 m = new Tk40(); Tk40 rr = new Tk40();
        int maxCol = cTime;
        int[] cols = new int[] { cTime, cStateM, cSchedM, cCurM, cStateR, cSchedR, cCurR };
        for (int w = 0; w < cols.Length; w++) if (cols[w] > maxCol) maxCol = cols[w];
        bool[] want = new bool[maxCol + 1];
        for (int w = 0; w < cols.Length; w++) if (cols[w] >= 0) want[cols[w]] = true;
        string[] tok = new string[maxCol + 1];
        using (StreamReader sr = new StreamReader(path, enc, true, 1048576)) {
            for (int i = 0; i < skip; i++) { if (sr.EndOfStream) break; sr.ReadLine(); }
            while (!sr.EndOfStream) {
                string line = sr.ReadLine();
                if (string.IsNullOrEmpty(line)) continue;
                PickCols(line, delim, want, tok);
                if (tok[cTime] == null) continue;
                double ts;
                if (!double.TryParse(tok[cTime].Trim(), NumberStyles.Float, Inv, out ts)) continue;
                r.Rows++;
                if (double.IsNaN(r.TFirst)) r.TFirst = ts;
                r.TLast = ts;
                if (cStateM >= 0 || cSchedM >= 0 || cCurM >= 0)
                    Process(r, r.EvM, r.SegM, m, tok, cStateM, cSchedM, cCurM, ts, file, stable, ax2, ax4, map, eventGap);
                if (cStateR >= 0 || cSchedR >= 0 || cCurR >= 0)
                    Process(r, r.EvR, r.SegR, rr, tok, cStateR, cSchedR, cCurR, ts, file, stable, ax2, ax4, map, eventGap);
            }
        }
        if (r.Rows > 0) { Finish(r.EvM, r.SegM, m, r.TLast, file); Finish(r.EvR, r.SegR, rr, r.TLast, file); }
        r.StM = m.StCount; r.StR = rr.StCount;
        return r;
    }
}
'@
try { Add-Type -TypeDefinition $coreSrc -Language CSharp -ErrorAction Stop }
catch { Fail ('C# 解析内核编译失败: ' + $_.Exception.Message) }

# ============================================================================
#  二、逐文件解析
# ============================================================================
Enter-Phase 'PARSE'
$inv = [System.Globalization.CultureInfo]::InvariantCulture
$axis2Vals = @('2','3','4','5','6','7')
$axis4Vals = @('10','11','12','19','20','21')
# 稳定档位原始值：R档/空档/1~4档；未定义(0)、P档(1)不参与档位更新
$stableGearRaw = @('2','3','4','5','6','7')
$gearEvents = @{ '中桥' = (New-Object System.Collections.ArrayList); '后桥' = (New-Object System.Collections.ArrayList) }
$stateSegs  = @{ '中桥' = (New-Object System.Collections.ArrayList); '后桥' = (New-Object System.Collections.ArrayList) }
$fileInfo = New-Object System.Collections.ArrayList
$nTotalRows = 0
$badGear = 0
$shortCnt = 0
$script:StCount = @{ '中桥' = 0; '后桥' = 0 }
$script:UnknownStates = @{}
$ordDict = New-Object 'System.Collections.Generic.Dictionary[string,int]'
foreach ($k in $script:GearOrdMap.Keys) { $ordDict[[string]$k] = [int]$script:GearOrdMap[$k] }

foreach ($fp in $files) {
    $fi = New-Object System.IO.FileInfo -ArgumentList $fp
    $lines = New-Object System.Collections.ArrayList
    $headSr = New-Object System.IO.StreamReader($fp, [System.Text.Encoding]::GetEncoding(936), $true, 1048576)
    try { for ($hi = 0; $hi -lt 80 -and -not $headSr.EndOfStream; $hi++) { [void]$lines.Add($headSr.ReadLine()) } }
    finally { $headSr.Close() }
    $lines = $lines.ToArray([string])
    if ($lines.Length -lt 2) { Write-Log ('  跳过: ' + $fi.Name) 'WARN'; continue }

    # ---- 自动识别格式 ----
    $delim = ','
    $hdrIdx = -1
    $scan = [math]::Min(60, $lines.Length)
    for ($i = 0; $i -lt $scan; $i++) {
        $ln2 = $lines[$i]
        if ($ln2 -eq '') { continue }
        $d = ','
        if ($ln2.Contains("`t")) { $d = "`t" }
        $f0 = $ln2.Split($d)[0].Trim().Trim('"')
        if ($f0 -ieq 'time') { $hdrIdx = $i; $delim = $d; break }
    }
    if ($hdrIdx -lt 0) { $hdrIdx = 0; $delim = ',' }
    $header = $lines[$hdrIdx].Split($delim)
    $colCount = $header.Length

    $dataStart = $hdrIdx + 1
    $guard2 = 0
    while ($dataStart -lt $lines.Length -and $guard2 -lt 20) {
        $guard2++
        $t2 = $lines[$dataStart]
        if ($t2 -eq '') { $dataStart++; continue }
        $f0 = $t2.Split($delim)[0].Trim()
        $num2 = 0.0
        if ([double]::TryParse($f0, [System.Globalization.NumberStyles]::Float, $inv, [ref]$num2)) { break }
        $dataStart++
    }
    Write-Log ('  格式: ' + $(if ($delim -eq "`t") { 'ETAS ASCI (Tab)' } else { 'CSV (逗号)' }) + '  表头行=' + ($hdrIdx+1) + ' 数据起=' + ($dataStart+1) + ' 列数=' + $colCount)

    $iTime = -1
    $cStateM = -1; $cStateR = -1; $cSchedM = -1; $cSchedR = -1; $cCurM = -1; $cCurR = -1
    for ($i = 0; $i -lt $colCount; $i++) {
        $hn = $header[$i].Trim()
        if ($iTime -lt 0 -and $hn -like ('*' + $Cfg.ColTime + '*')) { $iTime = $i }
        if ($hn -like ('*' + $Cfg.ColState + '*')) { if ($hn -like ('*' + $Cfg.ColStateR + '*')) { if ($cStateR -lt 0) { $cStateR = $i } } else { if ($cStateM -lt 0) { $cStateM = $i } } }
        if ($hn -like ('*' + $Cfg.ColSchedM + '*')) { if ($cSchedM -lt 0) { $cSchedM = $i } }
        if ($hn -like ('*' + $Cfg.ColSchedR + '*')) { if ($cSchedR -lt 0) { $cSchedR = $i } }
        if ($hn -like '*CurrentGear*') {
            if ($hn.Contains('_[0]')) { if ($cCurM -lt 0) { $cCurM = $i } }
            elseif ($hn.Contains('_[1]')) { if ($cCurR -lt 0) { $cCurR = $i } }
        }
    }
    if ($cSchedM -lt 0 -and $cCurM -lt 0 -and $cStateM -lt 0) {
        Write-Log ('  跳过（未找到档位/状态列）: ' + $fi.Name) 'WARN'
        continue
    }
    if ($iTime -lt 0) { $iTime = 0 }
    Write-Log ('  列: time=' + ($iTime+1) + ' 状态M=' + ($cStateM+1) + ' 状态R=' + ($cStateR+1) + ' 目标M=' + ($cSchedM+1) + ' 目标R=' + ($cSchedR+1) + ' 当前M=' + ($cCurM+1) + ' 当前R=' + ($cCurR+1))

    $r = [Core40]::Run($fp, [System.Text.Encoding]::GetEncoding(936), $dataStart, [char]$delim,
        $iTime, $cStateM, $cSchedM, $cCurM, $cStateR, $cSchedR, $cCurR, $fi.Name,
        [double]$EventGap, $stableGearRaw, $axis2Vals, $axis4Vals, $ordDict)

    foreach ($e in $r.EvM) {
        $t1v = $null; if ($e.HasT1) { $t1v = [double]$e.T1 }
        [void]$gearEvents['中桥'].Add(@{ File = $e.File; T0 = [double]$e.T0; T1 = $t1v; From = $e.From; To = $e.To; Done = $e.Done })
    }
    foreach ($e in $r.EvR) {
        $t1v = $null; if ($e.HasT1) { $t1v = [double]$e.T1 }
        [void]$gearEvents['后桥'].Add(@{ File = $e.File; T0 = [double]$e.T0; T1 = $t1v; From = $e.From; To = $e.To; Done = $e.Done })
    }
    foreach ($sg in $r.SegM) { [void]$stateSegs['中桥'].Add($sg) }
    foreach ($sg in $r.SegR) { [void]$stateSegs['后桥'].Add($sg) }

    $nRows = [int]$r.Rows
    $badGear += [int]$r.BadGear
    $script:StCount['中桥'] += [int]$r.StM
    $script:StCount['后桥'] += [int]$r.StR
    if ($nRows -gt 0) {
        [void]$fileInfo.Add(@{ Name = $fi.Name; Rows = $nRows; T0 = [double]$r.TFirst; T1 = [double]$r.TLast })
        $nTotalRows += $nRows
        Write-Log ('  ' + $fi.Name + ': 行=' + $nRows + ' 中桥事件=' + $gearEvents['中桥'].Count + ' 后桥事件=' + $gearEvents['后桥'].Count)
    }
}
Exit-Phase ('累计行 ' + $nTotalRows)

# 保险过滤：任何 From/To 不是稳定档位的事件都不进入统计（如“空档→未定义”零时长事件）
foreach ($bk in @('中桥','后桥')) {
    $clean = New-Object System.Collections.ArrayList
    foreach ($e0 in $gearEvents[$bk]) {
        if (($stableGearRaw -contains [string]$e0.From) -and ($stableGearRaw -contains [string]$e0.To)) { [void]$clean.Add($e0) }
    }
    $gearEvents[$bk] = $clean
}

# ============================================================================
#  三、把状态段归入档位事件，补上各过程时间与拨叉动作
# ============================================================================
Enter-Phase 'ANALYZE'
$phaseSumBad = 0
$phaseBad = 0
$phaseSumEvents = 0
$phaseBadList = New-Object System.Collections.ArrayList

foreach ($bk in @('中桥','后桥')) {
    # ---- 关键：按"文件"分组处理 ----
    # 不同文件的时间轴都从 0 左右开始，混在一起按时间归属会张冠李戴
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

    $unfinished = 0
    foreach ($fn in $byFile.Keys) {
        $evs = @($byFile[$fn].Evs | Sort-Object { [double]$_.T0 })
        $segs = @($byFile[$fn].Segs | Sort-Object { [double]$_.T0 })
        if ($evs.Count -eq 0) { continue }

        $segN = $segs.Count
        $segMids = New-Object double[] $segN
        for ($sj = 0; $sj -lt $segN; $sj++) { $segMids[$sj] = ([double]$segs[$sj].T0 + [double]$segs[$sj].T1) / 2.0 }
        $segLo = 0
        for ($i = 0; $i -lt $evs.Count; $i++) {
            $ev = $evs[$i]
            $t1 = [double]$ev.T1
            if ($null -eq $ev.T1) { $t1 = [double]$ev.T0 }
            $evT0 = [double]$ev.T0
            while ($segLo -lt $segN -and $segMids[$segLo] -lt $evT0) { $segLo++ }

            $seq = New-Object System.Collections.ArrayList
            $phaseDur = @{}
            $ax2 = 0; $ax4 = 0; $lastAxis = ''
            $hasFail = $false
            $failCnt = 0; $failMs = 0.0; $retryCnt = 0
            $phaseCount = @{}

            for ($sj = $segLo; $sj -lt $segN; $sj++) {
                if ($segMids[$sj] -gt $t1) { break }
                $sg = $segs[$sj]
                $v = [string]$sg.Val
                if ($v -eq '0') { continue }
                $txt = Get-StateText $v
                if ($txt.StartsWith('未知(')) { $script:UnknownStates[$v] = $true }
                if ($seq.Count -eq 0 -or $seq[$seq.Count - 1] -ne $txt) { [void]$seq.Add($txt) }
                $dd = ([double]$sg.T1 - [double]$sg.T0) * 1000.0
                if (-not $phaseDur.ContainsKey($txt)) { $phaseDur[$txt] = 0.0 }
                $phaseDur[$txt] += $dd
                if (-not $phaseCount.ContainsKey($txt)) { $phaseCount[$txt] = 0 }
                $phaseCount[$txt]++
                if ($FailSet -contains $v) { $hasFail = $true; $failCnt++; $failMs += $dd }
                $axis = ''
                if ($Axis2 -contains $v) { $axis = '2' } elseif ($Axis4 -contains $v) { $axis = '4' }
                if ($axis -ne '' -and $axis -ne $lastAxis) {
                    if ($axis -eq '2') { $ax2++ } else { $ax4++ }
                    $lastAxis = $axis
                }
            }

            $durMs = ($t1 - [double]$ev.T0) * 1000.0
            $ev.DurMs = $durMs
            $ev.Valid = ($durMs -ge $MinShiftMs)
            if (-not $ev.Valid) { $shortCnt++ }
            foreach ($k2 in $phaseCount.Keys) { if ($phaseCount[$k2] -gt 1) { $retryCnt += ($phaseCount[$k2] - 1) } }
            foreach ($pn in @('2轴摘档','2轴调速','2轴进档','4轴摘档','4轴调速','4轴进档')) {
                if (-not $phaseDur.ContainsKey($pn)) { continue }
                $pv = [double]$phaseDur[$pn]
                if ($pv -le [double]$Cfg.MinPhaseMs) {
                    $phaseBad++
                    [void]$phaseBadList.Add([string]$ev.File + ' ' + [string]$ev.T0 + ' ' + $pn + '=' + [string]::Format('{0:0}', $pv) + 'ms')
                }
            }
            $phaseSum = 0.0
            foreach ($pv2 in $phaseDur.Values) { $phaseSum += [double]$pv2 }
            $ev.PhaseSum = $phaseSum
            $ev.PhaseBad = ([math]::Abs($phaseSum - $durMs) -gt 1.0)
            $ev.FailCnt = $failCnt
            $ev.FailMs = $failMs
            $ev.RetryCnt = $retryCnt
            $ev.Seq = ($seq -join '→')
            $ev.PhaseDur = $phaseDur
            $ev.Ax2 = $ax2
            $ev.Ax4 = $ax4
            $ev.HasFail = $hasFail
            if ($ev.PhaseBad) { $phaseSumEvents++ }
            if (-not $ev.Done) { $unfinished++ }
        }
    }
    Write-Log ('  ' + $bk + ': 文件=' + $byFile.Keys.Count + ' 档位事件=' + $gearEvents[$bk].Count + ' 状态序列数=' + $script:StCount[$bk] + ' 未完成=' + $unfinished)
}
Exit-Phase

# ============================================================================
#  四、写 xlsx
# ============================================================================
Enter-Phase 'WRITE'
$pkg = New-Book -Path $OutFile -Names @('中桥换挡事件', '后桥换挡事件', '切换统计', '过程时长汇总', '状态分段', '文件清单', '数据校验')

# --- 事件表 ---
$sheetNo = 1
$crossBad = 0
foreach ($bk in @('中桥','后桥')) {
    # 状态耗时列（按 StateMap 固定顺序）
    $phaseCols = @()
    foreach ($sv2 in @('7','3','5','2','20','21','10','11')) { $phaseCols += ,@($sv2, $StateMap[$sv2]) }

    $w = @(6, 22, 13, 13, 10, 16, 9, 70)
    foreach ($pc in $phaseCols) { $w += 9 }
    $sh = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths $w
    $hdr = @('序号','文件','起始(s)','结束(s)','时长(ms)','档位切换','是否失败','状态序列')
    foreach ($pc in $phaseCols) { $hdr += $pc[1] }
    Add-SheetRow -Sheet $sh -Bold $true -Values $hdr

    $seqE = 0
    foreach ($ev in $gearEvents[$bk]) {
        $seqE++
        $dur = 0.0
        if ($null -ne $ev.T1) { $dur = ([double]$ev.T1 - [double]$ev.T0) * 1000.0 }
        $gFrom = Get-GearTextStr ([string]$ev.From)
        $gTo = Get-GearTextStr ([string]$ev.To)
        $cmt = $gFrom + '→' + $gTo
        # 失败/重试一列
        $fr = $(if ([int]$ev.FailCnt -gt 0 -or [int]$ev.RetryCnt -gt 0) { 'Y' } else { 'N' })
        $vals = @(
            [int]$seqE, [string]$ev.File,
            [double][math]::Round([double]$ev.T0, 6),
            $(if ($null -ne $ev.T1) { [double][math]::Round([double]$ev.T1, 6) } else { '' }),
            [double][math]::Round($dur, 1),
            $cmt,
            $fr,
            [string]$ev.Seq
        )
        foreach ($pc in $phaseCols) {
            $pv = 0.0
            if ($ev.PhaseDur.ContainsKey($pc[1])) { $pv = [double]$ev.PhaseDur[$pc[1]] }
            if ($pv -le 0) { $vals += '/' } else { $vals += [double][math]::Round($pv, 0) }
        }
        Add-SheetRow -Sheet $sh -Bold $false -Values $vals
    }
    Close-SheetXml -Sheet $sh
    $sheetNo++
}

# --- 切换统计 ---
$sh3 = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(20, 8, 16, 8, 14, 12)
Add-SheetRow -Sheet $sh3 -Bold $true -Values @('文件','桥','切换类型','次数','平均时长(ms)','合计(ms)')
$sheetNo++
foreach ($bk in @('中桥','后桥')) {
    $agg = @{}
    foreach ($ev in $gearEvents[$bk]) {
        $l1 = Get-GearTextStr ([string]$ev.From)
        $l2 = Get-GearTextStr ([string]$ev.To)
        $lbl = $l1 + '→' + $l2
        $key = [string]$ev.File + '|' + $lbl
        if (-not $agg.ContainsKey($key)) { $agg[$key] = @{ File = [string]$ev.File; Lbl = $lbl; Cnt = 0; Dur = 0.0 } }
        $agg[$key].Cnt++
        $agg[$key].Dur += ([double]$ev.T1 - [double]$ev.T0) * 1000.0
    }
    foreach ($key in ($agg.Keys | Sort-Object)) {
        $a2 = $agg[$key]
        $avg = 0.0
        if ($a2.Cnt -gt 0) { $avg = [double]$a2.Dur / [double]$a2.Cnt }
        Add-SheetRow -Sheet $sh3 -Bold $false -Values @([string]$a2.File, [string]$bk, [string]$a2.Lbl, [int]$a2.Cnt, [double][math]::Round($avg,1), [double][math]::Round([double]$a2.Dur,1))
    }
}

# 各档位的轴角度位置（记住规律用）
Add-SheetRow -Sheet $sh3 -Bold $false -Values @('')
Add-SheetRow -Sheet $sh3 -Bold $true  -Values @('各档位轴位置')
Add-SheetRow -Sheet $sh3 -Bold $true  -Values @('档位','2轴角度','4轴角度')
$gtAll = $Cfg.GearTable
if ($null -ne $gtAll) {
    foreach ($gk in @('0','1','2','3','4')) {
        if (-not $gtAll.ContainsKey($gk)) { continue }
        $pp = ([string]$gtAll[$gk]).Split(',')
        $nm = Get-GearTextByOrd ([int]$gk)
        Add-SheetRow -Sheet $sh3 -Bold $false -Values @([string]$nm, (Get-PosText $pp[1]), (Get-PosText $pp[0]))
    }
}
Close-SheetXml -Sheet $sh3

# --- 过程时长汇总（按 文件+切换类型 分组）---
$metricNames = @('总时长','2轴摘档','2轴调速','2轴进档','4轴摘档','4轴调速','4轴进档')
$shS = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(20, 8, 16, 8, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10)
$hdrs = @('文件','桥','切换类型','次数')
foreach ($mn in $metricNames) { $hdrs += @(($mn+'_avg'), ($mn+'_max'), ($mn+'_min')) }
$hdrs += @('阶段合计_avg','逐条校验')
Add-SheetRow -Sheet $shS -Bold $true -Values $hdrs
$sheetNo++
foreach ($bk in @('中桥','后桥')) {
    $grp = @{}
    foreach ($ev in $gearEvents[$bk]) {
        $l1 = Get-GearTextStr ([string]$ev.From)
        $l2 = Get-GearTextStr ([string]$ev.To)
        $lbl = $l1 + '→' + $l2
        $key = [string]$ev.File + '|' + $lbl
        if (-not $grp.ContainsKey($key)) { $grp[$key] = @{ File = [string]$ev.File; Lbl = $lbl; Bad = 0 } }
        $g = $grp[$key]
        if ($ev.PhaseBad) { $g.Bad++ }
        $tot = ([double]$ev.T1 - [double]$ev.T0) * 1000.0
        if (-not $g.ContainsKey('总时长')) { $g['总时长'] = New-Object System.Collections.ArrayList }
        [void]$g['总时长'].Add($tot)
        foreach ($pn2 in $ev.PhaseDur.Keys) {
            if (-not $g.ContainsKey($pn2)) { $g[$pn2] = New-Object System.Collections.ArrayList }
            [void]$g[$pn2].Add([double]$ev.PhaseDur[$pn2])
        }
        # 未出现的阶段补 0，便于统一求平均
        foreach ($pn3 in @('2轴卸扭','2轴摘档','2轴调速','2轴进档','2轴进档失败','4轴卸扭','4轴摘档','4轴调速','4轴进档','4轴进档失败')) {
            if (-not $g.ContainsKey($pn3)) { $g[$pn3] = New-Object System.Collections.ArrayList }
            if ($g[$pn3].Count -lt $g['总时长'].Count) { [void]$g[$pn3].Add(0.0) }
        }
    }
    foreach ($key in ($grp.Keys | Sort-Object)) {
        $g = $grp[$key]
        $row = @([string]$g.File, [string]$bk, [string]$g.Lbl, [int]$g['总时长'].Count)
        $sumAvg = 0.0
        $allPhases = @('2轴卸扭','2轴摘档','2轴调速','2轴进档','2轴进档失败','4轴卸扭','4轴摘档','4轴调速','4轴进档','4轴进档失败')
        foreach ($ap in $allPhases) {
            if ($g.ContainsKey($ap)) {
                $nzA = @($g[$ap] | Where-Object { [double]$_ -gt 0 })
                if ($nzA.Count -gt 0) { $sumAvg += ($nzA | Measure-Object -Average).Average }
            }
        }
        foreach ($mn in $metricNames) {
            $arr = $g[$mn]
            $avg = 0.0; $mx = 0.0; $mi = 0.0
            $hasVal = $false
            if ($null -ne $arr -and $arr.Count -gt 0) {
                $nz = @($arr | Where-Object { [double]$_ -gt 0 })
                if ($nz.Count -gt 0) {
                    $stat = $nz | Measure-Object -Average -Maximum -Minimum
                    $avg = [double]$stat.Average; $mx = [double]$stat.Maximum; $mi = [double]$stat.Minimum
                    $hasVal = $true
                }
            }
            if ($mn -ne '总时长' -and -not $hasVal) {
                $row += @('/', '/', '/')
            } else {
                $row += @([double][math]::Round($avg,1), [double][math]::Round($mx,1), [double][math]::Round($mi,1))
            }
        }
        $chk = 'OK'
        if ($g.Bad -gt 0) { $chk = '不符(' + [string]$g.Bad + '/' + [string]$g['总时长'].Count + ')' }
        $row += @([double][math]::Round($sumAvg,1), $chk)
        Add-SheetRow -Sheet $shS -Bold $false -Values $row
    }
}
Close-SheetXml -Sheet $shS

# --- 状态分段 ---# --- 状态分段 ---
$sh4 = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(10, 24, 14, 14, 12, 8, 18, 10, 10)
Add-SheetRow -Sheet $sh4 -Bold $true -Values @('桥','文件','起始(s)','结束(s)','持续(ms)','状态值','含义','目标档','当前档')
$sheetNo++
foreach ($bk in @('中桥','后桥')) {
    foreach ($sg in $stateSegs[$bk]) {
        $d = ([double]$sg.T1 - [double]$sg.T0) * 1000.0
        $gtS = ''
        if ($null -ne $sg.Sched -and [string]$sg.Sched -ne '') { $gtS = Get-GearTextStr ([string]$sg.Sched) }
        $gtC = ''
        if ($null -ne $sg.Cur -and [string]$sg.Cur -ne '') { $gtC = Get-GearTextStr ([string]$sg.Cur) }
        Add-SheetRow -Sheet $sh4 -Bold $false -Values @([string]$bk, [string]$sg.File, [double][math]::Round([double]$sg.T0,6), [double][math]::Round([double]$sg.T1,6), [double][math]::Round($d,1), [string]$sg.Val, (Get-StateText ([string]$sg.Val)), $gtS, $gtC)
    }
}
Close-SheetXml -Sheet $sh4

# --- 文件清单 ---
$shF = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(34, 10, 14, 14, 12)
Add-SheetRow -Sheet $shF -Bold $true -Values @('文件','行数','起始(s)','结束(s)','时长(s)')
$sheetNo++
foreach ($f2 in $fileInfo) {
    Add-SheetRow -Sheet $shF -Bold $false -Values @([string]$f2.Name, [int]$f2.Rows, [double][math]::Round([double]$f2.T0,3), [double][math]::Round([double]$f2.T1,3), [double][math]::Round(([double]$f2.T1 - [double]$f2.T0),3))
}
Close-SheetXml -Sheet $shF

# --- 数据校验 ---
$shX = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(30, 22)
Add-SheetRow -Sheet $shX -Bold $true -Values @('项目','值')
Add-SheetRow -Sheet $shX -Bold $false -Values @('文件数', [int]$files.Count)
Add-SheetRow -Sheet $shX -Bold $false -Values @('累计数据行数', [int]$nTotalRows)
Add-SheetRow -Sheet $shX -Bold $false -Values @('中桥换挡事件', [int]$gearEvents['中桥'].Count)
Add-SheetRow -Sheet $shX -Bold $false -Values @('后桥换挡事件', [int]$gearEvents['后桥'].Count)
Add-SheetRow -Sheet $shX -Bold $false -Values @('档位值无法解析(次)', [int]$badGear)
$unkTxt = ''
if ($script:UnknownStates.Count -gt 0) { $unkTxt = (($script:UnknownStates.Keys | Sort-Object) -join ',') }
Add-SheetRow -Sheet $shX -Bold $false -Values @('未识别状态值', $unkTxt)
Add-SheetRow -Sheet $shX -Bold $false -Values @('未识别状态值(个)', [int]$script:UnknownStates.Count)
Add-SheetRow -Sheet $shX -Bold $false -Values @('档位与拨叉动作不符(条)', [int]$crossBad)
Add-SheetRow -Sheet $shX -Bold $false -Values @('过程时长与事件时长不符(条)', [int]$phaseSumEvents)
Add-SheetRow -Sheet $shX -Bold $false -Values @('异常短阶段(条)', [int]$phaseBad)
$pbTxt = ''
if ($phaseBadList.Count -gt 0) { $pbTxt = (@($phaseBadList | Select-Object -First 10) -join ' | ') }
Add-SheetRow -Sheet $shX -Bold $false -Values @('异常短阶段明细(前10)', $pbTxt)
$diffM = $gearEvents['中桥'].Count - [int]$script:StCount['中桥']
$diffR = $gearEvents['后桥'].Count - [int]$script:StCount['后桥']
Add-SheetRow -Sheet $shX -Bold $false -Values @('中桥 档位事件数', [int]$gearEvents['中桥'].Count)
Add-SheetRow -Sheet $shX -Bold $false -Values @('中桥 状态序列数', [int]$script:StCount['中桥'])
Add-SheetRow -Sheet $shX -Bold $false -Values @('中桥 差值(档位-状态)', [int]$diffM)
Add-SheetRow -Sheet $shX -Bold $false -Values @('后桥 档位事件数', [int]$gearEvents['后桥'].Count)
Add-SheetRow -Sheet $shX -Bold $false -Values @('后桥 状态序列数', [int]$script:StCount['后桥'])
Add-SheetRow -Sheet $shX -Bold $false -Values @('后桥 差值(档位-状态)', [int]$diffR)
Close-SheetXml -Sheet $shX

Close-Book $pkg
Exit-Phase

if ($SummaryFile -ne '') {
    $lines = New-Object System.Collections.ArrayList
    foreach ($bk in @('中桥','后桥')) {
        [void]$lines.Add([string]$bk + '|COUNT|' + [string]$gearEvents[$bk].Count)
        foreach ($ev in $gearEvents[$bk]) {
            [void]$lines.Add([string]$bk + '|EV|' + (Get-GearTextStr ([string]$ev.From)) + '->' + (Get-GearTextStr ([string]$ev.To)) + '|Ax2=' + [string]$ev.Ax2 + '|Ax4=' + [string]$ev.Ax4 + '|Done=' + [string]$ev.Done + '|Fail=' + [string]$ev.HasFail + '|Valid=' + [string]$ev.Valid)
        }
    }
    [System.IO.File]::WriteAllLines($SummaryFile, [string[]]$lines.ToArray(), (New-Object System.Text.UTF8Encoding($false)))
}
Write-Log ('完成: ' + $OutFile)
Write-Host ''
Write-Host ('  中桥换挡: ' + $gearEvents['中桥'].Count + ' 次 / 后桥换挡: ' + $gearEvents['后桥'].Count + ' 次') -ForegroundColor Green
Write-Host ('  档位与拨叉动作不符: ' + $crossBad + ' 条') -ForegroundColor $(if ($crossBad -gt 0) { 'Red' } else { 'Green' })
Write-Host ('  输出: ' + $OutFile) -ForegroundColor Cyan
