# ============================================================================
#  Tep / V4 换挡过程统计（空档、倒档、1档、2档之间的摘档/调速/进档时间）
#  信号：ETC2_TargetGear / ETC2_CurrentGear / ETC7_OutGearStatus /
#        ETC7_AdjustMotorSpeed / ETC7_InGearStatus
#  用法：run.bat                        处理本目录全部 csv/ascii/txt
#        run.bat -InFile "D:\a.csv"    只处理一个文件
#        run.bat -OutFile "D:\out.xlsx"
# ============================================================================
param(
    [string]$InFile = '',
    [string]$OutFile = '',
    [string]$LogFile = '',
    [string]$ConfigFile = '',
    [switch]$NoProgress,
    [switch]$NoTranscribe,
    [switch]$KillExcel
)

$ErrorActionPreference = 'Stop'
$script:Ver = '2026-12-15.v4'
$script:LogPath = ''
$script:Phase = 'INIT'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$utf8Bom = New-Object System.Text.UTF8Encoding($true)
$inv = [System.Globalization.CultureInfo]::InvariantCulture

# xlsx 直写依赖 .NET 压缩程序集（PowerShell 5.1 需要显式加载）
try { Add-Type -AssemblyName System.IO.Compression -ErrorAction SilentlyContinue } catch { }
try { Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue } catch { }

function Write-Log {
    param([string]$Msg, [string]$Level = 'INFO')
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss.fff')
    $line = '[' + $ts + '] [' + $Level.PadRight(5) + '] [' + $script:Phase.PadRight(8) + '] ' + $Msg
    Write-Host $line
    if ($script:LogPath -ne '') { try { [System.IO.File]::AppendAllText($script:LogPath, $line + "`r`n", $utf8NoBom) } catch { } }
}
function Enter-Phase { param([string]$Name) $script:Phase = $Name; Write-Log ('>> ' + $Name) }
function Exit-Phase { param([string]$Note = '') if ($Note -ne '') { Write-Log ('<< ' + $script:Phase + ' ' + $Note) } else { Write-Log ('<< ' + $script:Phase) } }
function Fail { param([string]$Msg) Write-Log $Msg 'ERROR'; throw $Msg }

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


# ============================================================================
#  一、INIT：路径、配置、档位映射、文件枚举
# ============================================================================
Enter-Phase 'INIT'
if ($LogFile -eq '') { $LogFile = Join-Path $PSScriptRoot 'signal_stats_v4.log' }
$script:LogPath = $LogFile
try { [System.IO.File]::WriteAllText($LogFile, '', $utf8NoBom) } catch { }
Write-Log '========== Tep V4 换挡过程统计（摘档/调速/进档） =========='
Write-Log ('版本: ' + $script:Ver + '   PowerShell ' + $PSVersionTable.PSVersion.ToString())
Write-Log ('脚本目录 : ' + $PSScriptRoot)

if ([string]::IsNullOrWhiteSpace($OutFile)) { $OutFile = Join-Path $PSScriptRoot '换挡统计.xlsx' }

if ($InFile -ne '') { $files = @((Resolve-Path -LiteralPath $InFile).Path) }
else {
    $files = @(Get-ChildItem -LiteralPath $PSScriptRoot -File -ErrorAction SilentlyContinue |
        Where-Object {
            $_.Name -match '\.(csv|ascii|txt)$' -and
            $_.Name -notlike 'config*' -and
            $_.Name -notlike 'gear_map*' -and
            $_.Name -notlike 'value_map*' -and
            $_.Name -notlike 'sample_*' -and
            $_.Name -notlike '*_plain*'
        } | Sort-Object Name | ForEach-Object { $_.FullName })
}
if ($files.Count -eq 0) { Fail '当前目录下没有 csv / ascii / txt 数据文件' }
Write-Log ('待处理文件 : ' + $files.Count + ' 个')
foreach ($f in $files) { Write-Log ('  ' + [System.IO.Path]::GetFileName($f)) }

# ---- 值归一化：十进制 / 浮点 / 十六进制 -> 十进制整数字符串 ----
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

# ---- 配置 ----
$Cfg = @{
    ColTime   = 'Time'
    ColTarget = 'ETC2_TargetGear'
    ColCurrent= 'ETC2_CurrentGear'
    ColOutGear= 'ETC7_OutGearStatus'
    ColAdjust = 'ETC7_AdjustMotorSpeed'
    ColInGear = 'ETC7_InGearStatus'
    EventGap  = 0.5
    MaxPhaseMs = 800
    MinPhaseMs = 5
    AbnOutMs = 300
    AbnAdjMs = 500
    AbnInMs  = 300
    GearMap   = @{
        '-1' = -1; '0' = 0; '1' = 1; '2' = 2
        '124' = -1; '125' = 0; '126' = 1; '127' = 2
        '251' = -2; '255' = -2
    }
}
$cfgPath = $ConfigFile
if ([string]::IsNullOrWhiteSpace($cfgPath)) { $cfgPath = Join-Path $PSScriptRoot 'config.txt' }
if (Test-Path -LiteralPath $cfgPath) {
    $cfgLines = $null
    try {
        $cfgLines = [System.IO.File]::ReadAllLines($cfgPath, (New-Object System.Text.UTF8Encoding($false)))
        foreach ($q in $cfgLines) { if ($q -match '\uFFFD') { $cfgLines = $null; break } }
    } catch { }
    if ($null -eq $cfgLines) { $cfgLines = [System.IO.File]::ReadAllLines($cfgPath, [System.Text.Encoding]::GetEncoding(936)) }
    $badCfg = 0
    foreach ($raw in $cfgLines) {
        $line = $raw.Trim()
        if ($line -eq '' -or $line.StartsWith('#')) { continue }
        $hp = $line.IndexOf('#')
        if ($hp -ge 0) { $line = $line.Substring(0, $hp).Trim() }
        if ($line -eq '') { continue }
        $eq = $line.IndexOf('=')
        if ($eq -lt 1) { $badCfg++; continue }
        $key = $line.Substring(0, $eq).Trim()
        $val = $line.Substring($eq + 1).Trim()
        if ($key.StartsWith('GearMap.')) {
            $gk = Get-ValKey $key.Substring(8)
            $gv = 0
            if ($gk -ne '' -and [int]::TryParse($val, [ref]$gv)) { $Cfg.GearMap[$gk] = $gv }
            else { $badCfg++; Write-Log ('  配置项无效，已忽略: ' + $line) 'WARN' }
        } elseif ($key -match '^Col[A-Za-z]+$') {
            $Cfg[$key] = $val
        } elseif ($key -eq 'EventGap') {
            $gv = 0.0
            if ([double]::TryParse($val, [ref]$gv) -and $gv -ge 0) { $Cfg.EventGap = $gv }
            else { $badCfg++; Write-Log ('  EventGap 无效，已忽略: ' + $val) 'WARN' }
        } elseif ($key -eq 'MaxPhaseMs') {
            $gv = 0.0
            if ([double]::TryParse($val, [ref]$gv) -and $gv -gt 0) { $Cfg.MaxPhaseMs = $gv }
            else { $badCfg++; Write-Log ('  MaxPhaseMs 无效，已忽略: ' + $val) 'WARN' }
        } elseif ($key -eq 'MinPhaseMs') {
            $gv = 0.0
            if ([double]::TryParse($val, [ref]$gv) -and $gv -ge 0) { $Cfg.MinPhaseMs = $gv }
            else { $badCfg++; Write-Log ('  MinPhaseMs 无效，已忽略: ' + $val) 'WARN' }
        } elseif ($key -eq 'AbnOutMs' -or $key -eq 'AbnAdjMs' -or $key -eq 'AbnInMs') {
            $gv = 0.0
            if ([double]::TryParse($val, [ref]$gv) -and $gv -gt 0) { $Cfg[$key] = $gv }
            else { $badCfg++; Write-Log ('  ' + $key + ' 无效，已忽略: ' + $val) 'WARN' }
        } else {
            $badCfg++
            Write-Log ('  未知配置项，已忽略: ' + $key) 'WARN'
        }
    }
    Write-Log ('已加载配置: ' + $cfgPath + '  (问题行 ' + $badCfg + ' 处)')
} else {
    Write-Log '未找到 config.txt，使用内置默认值' 'WARN'
}

$gearDict = New-Object 'System.Collections.Generic.Dictionary[int,int]'
foreach ($gk in $Cfg.GearMap.Keys) {
    $ki = 0
    if ([int]::TryParse([string]$gk, [ref]$ki)) { $gearDict[$ki] = [int]$Cfg.GearMap[$gk] }
}
Write-Log ('档位映射: ' + (($gearDict.Keys | Sort-Object | ForEach-Object { [string]$_ + '→' + [string]$gearDict[$_] }) -join '  '))
Exit-Phase

# ============================================================================
#  二、辅助函数：编码探测 / 分隔符 / 列定位
# ============================================================================
# ---- 明文/密文探测（借鉴 35D：企业 DLP 加密文件 Excel 能开、文本读取是乱码）----
function Test-IsPlainText {
    param([string]$Path)
    $fs = $null
    try {
        $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        $buf = New-Object 'byte[]' 4096
        $n = $fs.Read($buf, 0, 4096)
        $fs.Close(); $fs = $null
        if ($n -le 100) { return $true }
        $ok = 0; $hasSep = $false
        for ($i = 0; $i -lt $n; $i++) {
            $b = $buf[$i]
            if (($b -ge 32 -and $b -le 126) -or $b -eq 9 -or $b -eq 10 -or $b -eq 13 -or $b -ge 128) { $ok++ }
            if ($b -eq 44 -or $b -eq 9 -or $b -eq 59 -or $b -eq 124) { $hasSep = $true }
        }
        $ratio = $ok * 100.0 / [math]::Max($n, 1)
        if ($ratio -ge 90.0 -and $hasSep) { return $true }
        return $false
    } catch {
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
    $xl = $null; $wb = $null
    try {
        $xl = New-Object -ComObject Excel.Application
        $xl.Visible = $false
        $xl.DisplayAlerts = $false
        $xl.EnableEvents = $false
        try { $xl.AskToUpdateLinks = $false } catch { }
        try { $xl.Interactive = $false } catch { }
        try { $xl.AutomationSecurity = 1 } catch { }
        $wb = $xl.Workbooks.Add()
        $proj = $null; $vbErr = ''
        try { $proj = $wb.VBProject } catch { $proj = $null; $vbErr = $_.Exception.Message }
        if ($null -eq $proj) {
            Fail ('无法访问 VBA 工程。请在 Excel：文件->选项->信任中心->信任中心设置->宏设置，勾选「信任对 VBA 工程对象模型的访问」后重跑。原始错误: ' + $vbErr)
        }
        $comp = $proj.VBComponents.Add(1)
        $comp.Name = 'SigStats'
        $comp.CodeModule.AddFromString($vbaCode)
        $ping = $null
        try { $ping = [string]$xl.Run('SigStats.Ping') } catch {
            try {
                $t = $xl.GetType()
                $ping = [string]$t.InvokeMember('Run', [System.Reflection.BindingFlags]::InvokeMethod, $null, $xl, @('SigStats.Ping'))
            } catch { Fail ('宏无法运行: ' + $_.Exception.Message) }
        }
        if ($ping -ne 'pong') { Fail ('宏运行异常，返回: ' + $ping) }
        if (Test-Path -LiteralPath $OutPath) { Remove-Item -LiteralPath $OutPath -Force -ErrorAction SilentlyContinue }
        $res = ''
        try { $res = [string]$xl.Run('SigStats.CopyPlain', ($InPath + '|' + $OutPath)) }
        catch {
            try {
                $t = $xl.GetType()
                $res = [string]$t.InvokeMember('Run', [System.Reflection.BindingFlags]::InvokeMethod, $null, $xl, @('SigStats.CopyPlain', ($InPath + '|' + $OutPath)))
            } catch { Fail ('VBA 转写失败: ' + $_.Exception.Message) }
        }
        if ($res -notmatch '^OK') {
            $hint = ''
            if ($res -match '^ERR 0') { $hint = '  —— 常见原因：Excel 开着同名文件 / EXCEL.EXE 残留(任务管理器结束) / 输出目录不可写' }
            Fail ('VBA 转写失败: ' + $res + $hint)
        }
        if (-not (Test-Path -LiteralPath $OutPath)) { Fail ('转写后未生成明文文件: ' + $OutPath) }
        if ($res -match 'bytes=([0-9]+)') {
            $nBytes = [double]$Matches[1]
            $plainInfo = New-Object System.IO.FileInfo -ArgumentList $OutPath
            if ([math]::Abs([double]$plainInfo.Length - $nBytes) -gt 64) { Fail ('转写大小不一致，可能截断') }
        }
        if (-not (Test-IsPlainText $OutPath)) { Fail ('转写后仍是密文: ' + $OutPath) }
        Write-Log ('  转写完成: ' + (New-Object System.IO.FileInfo -ArgumentList $OutPath).Length + ' bytes')
    } finally {
        try { if ($null -ne $wb) { $wb.Close($false) } } catch { }
        try { if ($null -ne $xl) { $xl.Quit() } } catch { }
        try { if ($null -ne $xl) { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($xl) } } catch { }
        [System.GC]::Collect(); [System.GC]::WaitForPendingFinalizers()
        $xl = $null; $wb = $null
    }
}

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

function Get-DelimFromLine {
    param([string]$Line)
    $best = ','; $bestN = -1
    foreach ($d in @(',', "`t", ';', '|')) {
        $n = 0
        for ($i = 0; $i -lt $Line.Length; $i++) { if ($Line[$i] -eq $d) { $n++ } }
        if ($n -gt $bestN) { $bestN = $n; $best = $d }
    }
    if ($bestN -le 0) { return ',' }
    return $best
}

function Split-HeaderLine {
    param([string]$Line, [char]$Delim)
    $p = $Line.Split($Delim)
    for ($i = 0; $i -lt $p.Length; $i++) { $p[$i] = $p[$i].Trim().Trim('"').Trim() }
    return $p
}

function Find-Col {
    param([string]$Key)
    if ([string]::IsNullOrWhiteSpace($Key)) { return -1 }
    $keys = @($Key -split '[,，;；]' | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })
    foreach ($k in $keys) {
        for ($ci = 0; $ci -lt $colCount; $ci++) {
            $hn = [string]$header[$ci]
            $p2 = $hn.LastIndexOf('::')
            if ($p2 -ge 0) { $hn = $hn.Substring($p2 + 2).Trim() }
            if ([string]::Equals($hn, $k, [System.StringComparison]::OrdinalIgnoreCase)) { return $ci }
        }
    }
    foreach ($k in $keys) {
        for ($ci = 0; $ci -lt $colCount; $ci++) {
            if (([string]$header[$ci]).IndexOf($k, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) { return $ci }
        }
    }
    return -1
}

# ============================================================================
#  三、C# 解析内核
# ============================================================================
$coreSrc = @'
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;

public class Ev4 {
    public string File;
    public double T0, T1;
    public bool HasT1;
    public int FromG, ToG;
    public double DurOut, DurAdj, DurIn;
    public bool SeenOut, SeenAdj, SeenIn;
    public bool Done;
    public int TermPulses;              // 终止状态完整脉冲(1->0)次数
    public int Retries;                 // 终止状态重复脉冲次数（0=无重复）
    public double ZeroStart;            // 终止状态最近一次归零时刻
    public bool HasZero;
    // 各阶段每次脉冲的时长（重复段分别记录）；只按状态自身持续时间，不做间隙补齐
    public List<double> OccOut = new List<double>();
    public List<double> OccAdj = new List<double>();
    public List<double> OccIn  = new List<double>();
}
public class P4 {
    public string File;                 // 来源文件
    public string Kind;                 // 摘档/调速/进档
    public double T0, T1;               // 脉冲起止
    public int Tgt = int.MinValue;      // 脉冲开始时的目标档
    public int Cur = int.MinValue;      // 脉冲开始时的当前档
}
public class Res4 {
    public List<Ev4> Events = new List<Ev4>();
    public List<P4> Pulses = new List<P4>();   // 三个状态信号的全部脉冲（状态分段表用）
    public int DropNoPulse;             // 丢弃的纯档位跳变（三状态均无脉冲）次数
    public int Rows;
    public double TFirst = double.NaN, TLast = double.NaN;
    public int BadGear, BadStatus;
    public Dictionary<string,int> BadVals = new Dictionary<string,int>();
}
public static class Core4 {
    static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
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
    static int ToKey(string s) {
        if (s == null) return int.MinValue;
        string t = Clean(s);
        if (t.Length == 0) return int.MinValue;
        bool neg = false;
        if (t[0] == '-') { neg = true; t = t.Substring(1); }
        else if (t[0] == '+') { t = t.Substring(1); }
        if (t.Length > 2 && t[0] == '0' && (t[1] == 'x' || t[1] == 'X')) {
            long v;
            if (long.TryParse(t.Substring(2), NumberStyles.HexNumber, Inv, out v)) return (int)(neg ? -v : v);
            return int.MinValue;
        }
        double d;
        if (double.TryParse(t, NumberStyles.Float, Inv, out d)) return (int)(neg ? -d : d);
        return int.MinValue;
    }
    static int GearOf(string raw, Dictionary<int,int> map, out bool known) {
        known = true;
        if (raw == null) return int.MinValue;
        string t = Clean(raw);
        if (t.Length == 0) return int.MinValue;
        int k = ToKey(t);
        if (k != int.MinValue) {
            int v;
            if (map.TryGetValue(k, out v)) return v;
            known = false; return int.MinValue;
        }
        string l = t.ToLowerInvariant();
        if (l.IndexOf("neutral") >= 0 || l.IndexOf("noshift") >= 0 || l == "n") return 0;
        if (l.IndexOf("reverse") >= 0 || l == "r") return -1;
        if (l.IndexOf("first") >= 0) return 1;
        if (l.IndexOf("second") >= 0) return 2;
        known = false; return int.MinValue;
    }
    static int StatusOf(string raw) {
        if (raw == null) return -1;
        string t = Clean(raw);
        if (t.Length == 0) return -1;
        if (t == "1" || t.Equals("true", StringComparison.OrdinalIgnoreCase)) return 1;
        if (t == "0" || t.Equals("false", StringComparison.OrdinalIgnoreCase)) return 0;
        double d;
        if (double.TryParse(t, NumberStyles.Float, Inv, out d)) {
            if (d == 1.0) return 1;
            if (d == 0.0) return 0;
            return -2;
        }
        return -2;
    }
    static void Bad(Res4 r, string kind, string raw) {
        string k = kind + "|" + raw;
        if (!r.BadVals.ContainsKey(k)) r.BadVals[k] = 0;
        r.BadVals[k]++;
    }
    // 事件入列：合并文件边界可能出现 target/current 跳变但三个状态信号都没有脉冲，
    // 这不是真实换挡（摘档/调速/进档时间全为 0），丢弃，避免产生虚假事件或污染真实事件。
    // 最小脉冲门槛（ms）：状态信号的单点毛刺（如 0.4~1.1ms）不算一段
    public static double MinPulseMs = 5.0;
    // 按时间窗把全局脉冲归属到事件：时长与"是否重复"同源，必然一致
    static void AttrPulses(double T0, double T1, List<P4> pulse, double open, double now,
        int[] idx, List<double> occ, out double durMs) {
        durMs = 0.0;
        double tot = 0.0;
        double minSec = MinPulseMs / 1000.0;
        while (idx[0] < pulse.Count && pulse[idx[0]].T1 <= T0) idx[0]++;
        for (int k = idx[0]; k < pulse.Count; k++) {
            P4 p = pulse[k];
            if (p.T0 >= T1) break;
            double puD = p.T1 - p.T0;
            if (puD < minSec) continue;                 // 毛刺：忽略整段
            double a = Math.Max(p.T0, T0);
            double b = Math.Min(p.T1, T1);
            if (b - a > 1e-9) { tot += b - a; occ.Add(b - a); }
        }
        if (open >= 0) {
            double a = Math.Max(open, T0);
            double b = Math.Min(now, T1);
            if ((now - open) >= minSec && b - a > 1e-9) { tot += b - a; occ.Add(b - a); }
        }
        durMs = tot * 1000.0;
    }
    static void AddEv(Res4 r, Ev4 ev) {
        if (ev == null) return;
        r.Events.Add(ev);
    }
    // 扫描结束后：把每个脉冲整体归属到"重叠最多"的那个事件
    // （不再按时间窗切割 —— 跨边界的 100ms 脉冲不会被切成 1ms 碎片）
    // 由"状态分段"（脉冲）直接组装换挡事件：
    //   段与段间隔 > EventGap 断开为一组；一组 = 一次换挡事件
    static void BuildEvents(Res4 r, double gapSec, double tLast) {
        r.Events.Clear();
        List<P4> all = new List<P4>();
        foreach (P4 p in r.Pulses) {
            if ((p.T1 - p.T0) * 1000.0 >= MinPulseMs) all.Add(p);
        }
        all.Sort(delegate(P4 a, P4 b) { return a.T0.CompareTo(b.T0); });
        int i = 0;
        int prevToG = int.MinValue;
        while (i < all.Count) {
            List<P4> grp = new List<P4>();
            double gT1 = all[i].T1;
            grp.Add(all[i]); i++;
            while (i < all.Count && all[i].T0 - gT1 <= gapSec) {
                grp.Add(all[i]);
                if (all[i].T1 > gT1) gT1 = all[i].T1;
                i++;
            }
            int toG = grp[grp.Count - 1].Tgt;
            if (toG == int.MinValue) toG = 0;
            int fromG = prevToG;
            if (fromG == int.MinValue) {
                fromG = grp[0].Cur;
                if (fromG == int.MinValue) fromG = toG;
            }
            Ev4 e = new Ev4();
            e.File = grp[0].File == null ? "" : grp[0].File;
            e.T0 = grp[0].T0; e.T1 = gT1; e.HasT1 = true;
            e.FromG = fromG; e.ToG = toG;
            int termCnt = 0;
            foreach (P4 p2 in grp) {
                double d = p2.T1 - p2.T0;
                if (p2.Kind == "摘档") { e.DurOut += d * 1000.0; e.OccOut.Add(d); if (toG == 0) termCnt++; }
                else if (p2.Kind == "调速") { e.DurAdj += d * 1000.0; e.OccAdj.Add(d); }
                else if (p2.Kind == "进档") { e.DurIn += d * 1000.0; e.OccIn.Add(d); if (toG != 0) termCnt++; }
            }
            e.TermPulses = termCnt;
            e.Retries = termCnt > 1 ? termCnt - 1 : 0;
            e.Done = (gT1 < tLast - 1e-9);
            if (e.DurOut + e.DurAdj + e.DurIn > 0.0) { r.Events.Add(e); prevToG = toG; }
        }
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
    public static Res4 Run(string path, Encoding enc, int skip, char delim,
        int cTime, int cTgt, int cCur, int cOut, int cAdj, int cIn,
        string file, Dictionary<int,int> gearMap, double eventGap)
    {
        Res4 r = new Res4();
        int maxCol = cTime;
        int[] cols = new int[] { cTime, cTgt, cCur, cOut, cAdj, cIn };
        for (int w = 0; w < cols.Length; w++) if (cols[w] > maxCol) maxCol = cols[w];
        bool[] want = new bool[maxCol + 1];
        for (int w = 0; w < cols.Length; w++) if (cols[w] >= 0) want[cols[w]] = true;
        string[] tok = new string[maxCol + 1];

        int target = int.MinValue, curr = int.MinValue;
        bool hasTarget = false, hasCurr = false;
        bool targetSeeded = false;   // 目标档是否已用「当前档初值」播种
        int prevOut = 0, prevAdj = 0, prevIn = 0;
        double prevTs = double.NaN;
        Ev4 ev = null;
        // 全局脉冲表：与"事件"完全解耦（状态一变就记、记完清零）
        List<P4> pulOut = new List<P4>();
        List<P4> pulAdj = new List<P4>();
        List<P4> pulIn  = new List<P4>();
        double openOut = -1.0, openAdj = -1.0, openIn = -1.0;   // 正在进行的脉冲起点(-1=无)
        int openOutTgt = int.MinValue, openOutCur = int.MinValue;
        int openAdjTgt = int.MinValue, openAdjCur = int.MinValue;
        int openInTgt  = int.MinValue, openInCur  = int.MinValue;
        int[] iOut = new int[] { 0 }, iAdj = new int[] { 0 }, iIn = new int[] { 0 };   // 归属扫描游标
        double gapSec = (eventGap > 0.0) ? eventGap : 0.5;

        using (StreamReader sr = new StreamReader(path, enc, true, 1048576)) {
            for (int i = 0; i < skip; i++) { if (sr.EndOfStream) break; sr.ReadLine(); }
            while (!sr.EndOfStream) {
                string line = sr.ReadLine();
                if (string.IsNullOrEmpty(line)) continue;
                // 合并工具的接缝标记：// file:xxx => 文件边界，清空沿用状态
                if (line.Length >= 2 && line[0] == '/' && line[1] == '/') {
                    if (ev != null) {
                        ev.T1 = double.IsNaN(prevTs) ? ev.T0 : prevTs;
                        ev.HasT1 = true; ev.Done = false;
                        AddEv(r, ev);
                        ev = null;
                    }
                    if (openOut >= 0) { pulOut.Add(new P4 { Kind = "摘档", T0 = openOut, T1 = prevTs, Tgt = openOutTgt, Cur = openOutCur }); openOut = -1.0; }
                    if (openAdj >= 0) { pulAdj.Add(new P4 { Kind = "调速", T0 = openAdj, T1 = prevTs, Tgt = openAdjTgt, Cur = openAdjCur }); openAdj = -1.0; }
                    if (openIn  >= 0) { pulIn.Add(new P4  { Kind = "进档", T0 = openIn,  T1 = prevTs, Tgt = openInTgt,  Cur = openInCur  }); openIn  = -1.0; }
                    prevOut = 0; prevAdj = 0; prevIn = 0;
                    target = int.MinValue; hasTarget = false; targetSeeded = false;
                    curr = int.MinValue; hasCurr = false;
                    continue;
                }
                PickCols(line, delim, want, tok);
                if (tok[cTime] == null) continue;
                double ts;
                if (!double.TryParse(tok[cTime].Trim(), NumberStyles.Float, Inv, out ts)) continue;
                r.Rows++;
                if (double.IsNaN(r.TFirst)) r.TFirst = ts;
                r.TLast = ts;

                // ---- 读本行状态 ----
                int curOut = prevOut, curAdj = prevAdj, curIn = prevIn;
                int so = StatusOf(tok[cOut]);
                if (so == 0 || so == 1) curOut = so;
                else if (so == -2) { r.BadStatus++; Bad(r, "OutGearStatus", Clean(tok[cOut])); }
                int sa = StatusOf(tok[cAdj]);
                if (sa == 0 || sa == 1) curAdj = sa;
                else if (sa == -2) { r.BadStatus++; Bad(r, "AdjustMotorSpeed", Clean(tok[cAdj])); }
                int si = StatusOf(tok[cIn]);
                if (si == 0 || si == 1) curIn = si;
                else if (si == -2) { r.BadStatus++; Bad(r, "InGearStatus", Clean(tok[cIn])); }

                // ---- 读本行档位 ----
                bool tk = false, ck = false;
                int tg = int.MinValue, cg = int.MinValue;
                if (tok[cTgt] != null) {
                    tg = GearOf(tok[cTgt], gearMap, out tk);
                    if (!tk) { r.BadGear++; Bad(r, "TargetGear", Clean(tok[cTgt])); }
                }
                if (tok[cCur] != null) {
                    cg = GearOf(tok[cCur], gearMap, out ck);
                    if (!ck) { r.BadGear++; Bad(r, "CurrentGear", Clean(tok[cCur])); }
                }

                // ---- 时间回退 => 视为文件边界（合并/拼接接缝）----
                if (!double.IsNaN(prevTs) && ts + 1e-9 < prevTs) {
                    if (ev != null) {
                        ev.T1 = prevTs; ev.HasT1 = true; ev.Done = false;
                        AddEv(r, ev);
                        ev = null;
                    }
                    if (openOut >= 0) { pulOut.Add(new P4 { Kind = "摘档", T0 = openOut, T1 = prevTs, Tgt = openOutTgt, Cur = openOutCur }); openOut = -1.0; }
                    if (openAdj >= 0) { pulAdj.Add(new P4 { Kind = "调速", T0 = openAdj, T1 = prevTs, Tgt = openAdjTgt, Cur = openAdjCur }); openAdj = -1.0; }
                    if (openIn  >= 0) { pulIn.Add(new P4  { Kind = "进档", T0 = openIn,  T1 = prevTs, Tgt = openInTgt,  Cur = openInCur  }); openIn  = -1.0; }
                    prevOut = 0; prevAdj = 0; prevIn = 0;
                    target = int.MinValue; hasTarget = false; targetSeeded = false;
                    curr = int.MinValue; hasCurr = false;
                }

                // ---- 当前档更新 ----
                if (ck && cg >= -1 && cg <= 2) { curr = cg; hasCurr = true; }

                // ---- 目标档播种：首帧用当前档初值作起点，捕获文件开头就在进行的换挡 ----
                if (!targetSeeded && hasCurr) {
                    target = curr;
                    hasTarget = true;
                    targetSeeded = true;
                }

                // ---- 目标档变化 -> 切分/开事件 ----
                if (tk && tg >= -1 && tg <= 2) {
                    if (!hasTarget) { target = tg; hasTarget = true; targetSeeded = true; }
                    else if (tg != target) {
                        if (ev != null) {
                            // 有新目标档：前一事件按当前时刻截断入列
                            ev.T1 = ts; ev.HasT1 = true; ev.Done = false;
                            AddEv(r, ev); ev = null;
                        }
                        int from = hasCurr ? curr : target;
                        ev = new Ev4();
                        ev.File = file; ev.T0 = ts; ev.FromG = from; ev.ToG = tg;
                        target = tg;
                    }
                }

                // ---- 状态脉冲：全局记录，与事件无关（0→1 记起点，1→0 记一段）----
                if (curOut == 1 && openOut < 0) { openOut = ts; openOutTgt = target; openOutCur = curr; }
                else if (curOut == 0 && openOut >= 0) {
                    pulOut.Add(new P4 { Kind = "摘档", T0 = openOut, T1 = ts, Tgt = openOutTgt, Cur = openOutCur });
                    openOut = -1.0;
                }
                if (curAdj == 1 && openAdj < 0) { openAdj = ts; openAdjTgt = target; openAdjCur = curr; }
                else if (curAdj == 0 && openAdj >= 0) {
                    pulAdj.Add(new P4 { Kind = "调速", T0 = openAdj, T1 = ts, Tgt = openAdjTgt, Cur = openAdjCur });
                    openAdj = -1.0;
                }
                if (curIn == 1 && openIn < 0) { openIn = ts; openInTgt = target; openInCur = curr; }
                else if (curIn == 0 && openIn >= 0) {
                    pulIn.Add(new P4 { Kind = "进档", T0 = openIn, T1 = ts, Tgt = openInTgt, Cur = openInCur });
                    openIn = -1.0;
                }

                // ---- 事件关闭：终止状态归零不立即关，留 EventGap 容差窗口 ----
                if (ev != null) {
                    bool termOut = (ev.ToG == 0);
                    int prevTerm = termOut ? prevOut : prevIn;
                    int curTerm  = termOut ? curOut  : curIn;

                    // 终止状态出现新的 1 脉冲：取消挂起的关闭（仍是同一事件）
                    if (curTerm == 1 && prevTerm == 0 && ev.HasZero) {
                        ev.HasZero = false;
                    }
                    // 终止状态 1->0：记录归零时刻
                    if (prevTerm == 1 && curTerm == 0) {
                        ev.TermPulses++;
                        if (ev.TermPulses > 1) ev.Retries = ev.TermPulses - 1;
                        ev.ZeroStart = ts; ev.HasZero = true;
                        ev.T1 = ts; ev.HasT1 = true;
                    }
                    // 归零窗口超时 -> 真正关闭事件
                    if (ev.HasZero && (ts - ev.ZeroStart) > gapSec) {
                        ev.Done = true;   // 按终止状态正常关闭
                        AddEv(r, ev); ev = null;
                    }
                }

                prevOut = curOut; prevAdj = curAdj; prevIn = curIn;
                prevTs = ts;
            }
        }
        double tEnd = double.IsNaN(r.TLast) ? 0.0 : r.TLast;
        if (openOut >= 0) { pulOut.Add(new P4 { Kind = "摘档", T0 = openOut, T1 = tEnd, Tgt = openOutTgt, Cur = openOutCur }); openOut = -1.0; }
        if (openAdj >= 0) { pulAdj.Add(new P4 { Kind = "调速", T0 = openAdj, T1 = tEnd, Tgt = openAdjTgt, Cur = openAdjCur }); openAdj = -1.0; }
        if (openIn  >= 0) { pulIn.Add(new P4  { Kind = "进档", T0 = openIn,  T1 = tEnd, Tgt = openInTgt,  Cur = openInCur  }); openIn  = -1.0; }
        if (ev != null) {
            ev.T1 = double.IsNaN(r.TLast) ? ev.T0 : r.TLast;
            ev.HasT1 = true; ev.Done = false;
            AddEv(r, ev);
        }
        foreach (P4 px in pulOut) { px.File = file; r.Pulses.Add(px); }
        foreach (P4 px in pulAdj) { px.File = file; r.Pulses.Add(px); }
        foreach (P4 px in pulIn)  { px.File = file; r.Pulses.Add(px); }
        BuildEvents(r, gapSec, double.IsNaN(r.TLast) ? 0.0 : r.TLast);
        return r;
    }
}
'@
try { Add-Type -TypeDefinition $coreSrc -Language CSharp -ErrorAction Stop }
catch { Fail ('C# 解析内核编译失败: ' + $_.Exception.Message) }

# ============================================================================
#  四、PARSE：逐文件解析
# ============================================================================
Enter-Phase 'PARSE'
$allEvents = New-Object System.Collections.ArrayList
$allPulses = New-Object System.Collections.ArrayList
$fileInfo = New-Object System.Collections.ArrayList
$badVals = @{}
$nTotalRows = 0
$badGear = 0
$badStatus = 0
$dropNoPulse = 0

foreach ($fp in $files) {
    $fi = New-Object System.IO.FileInfo -ArgumentList $fp
    Write-Log ('---- ' + $fi.Name + ' (' + [math]::Round($fi.Length / 1MB, 2) + ' MB) ----')

    # 明文探测 / 转写（借鉴 35D）：DLP 加密文件 Excel 能打开，但文本读取是乱码
    $srcPath = $fp
    if (-not $NoTranscribe) {
        if (Test-IsPlainText $fp) {
            Write-Log '  明文，直接读取'
        } else {
            $tmpRoot = $env:TEMP
            if ([string]::IsNullOrWhiteSpace($tmpRoot)) { $tmpRoot = [System.IO.Path]::GetTempPath() }
            if ([string]::IsNullOrWhiteSpace($tmpRoot)) { $tmpRoot = $fi.DirectoryName }
            $safeName = ($fi.BaseName -replace '[^\w\u4e00-\u9fa5]', '_')
            $plainPath = Join-Path $tmpRoot ('tep_' + $safeName + '_plain.dat')
            if (Test-Path -LiteralPath $plainPath) { try { Remove-Item -LiteralPath $plainPath -Force } catch { } }
            # 清理残留 Excel，避免锁文件导致转写读到清零内容
            $stale = @(Get-Process -Name EXCEL -ErrorAction SilentlyContinue)
            if ($stale.Count -gt 0) {
                Write-Log ('  转写前发现 ' + $stale.Count + ' 个 EXCEL.EXE，结束它们') 'WARN'
                foreach ($sp in $stale) { try { Stop-Process -Id $sp.Id -Force } catch { } }
                Start-Sleep -Milliseconds 1200
            }
            Write-Log ('  检测为密文，走 Excel 转写: ' + $fi.Name) 'WARN'
            try { Invoke-ExcelTranscribe $fp $plainPath } catch {
                Write-Log ('  转写失败: ' + $_.Exception.Message) 'ERROR'; continue
            }
            $srcPath = $plainPath
        }
    }

    $encInfo = Get-EncInfo $srcPath
    $headLines = New-Object System.Collections.ArrayList
    $srHead = New-Object System.IO.StreamReader($srcPath, $encInfo.EncObj, $true, 1048576)
    try { for ($hi = 0; $hi -lt 80 -and -not $srHead.EndOfStream; $hi++) { [void]$headLines.Add($srHead.ReadLine()) } }
    finally { $srHead.Close() }
    $hl = $headLines.ToArray()
    if ($hl.Length -lt 2) { Write-Log ('  跳过（行数不足）: ' + $fi.Name) 'WARN'; continue }

    $delim = ','
    $hdrIdx = -1
    $scan = [math]::Min(60, $hl.Length)
    $bestCols = -1
    # Excel sep= 行
    for ($i = 0; $i -lt $scan; $i++) {
        if ($hl[$i] -match '^sep=(.)$') { $delim = [char]$Matches[1]; break }
    }
    # 选「首列以 Time/time/zeit 开头」且列数最多的行作为表头（借鉴 35D）
    for ($i = 0; $i -lt $scan; $i++) {
        $ln2 = $hl[$i]
        if ([string]::IsNullOrWhiteSpace($ln2)) { continue }
        $d = Get-DelimFromLine $ln2
        $parts = Split-HeaderLine $ln2 ([char]$d)
        $f0 = ([string]$parts[0]).Trim().Trim('"')
        if ($f0 -match '^Time' -or $f0 -ieq 'time' -or $f0 -ieq 'zeit') {
            if ($parts.Length -gt $bestCols) { $bestCols = $parts.Length; $hdrIdx = $i; $delim = $d }
        }
    }
    if ($hdrIdx -lt 0) { $hdrIdx = 0; $delim = Get-DelimFromLine $hl[0] }
    $delimCh = [char]$delim
    $header = Split-HeaderLine $hl[$hdrIdx] $delimCh
    $colCount = $header.Length
    Write-Log ('  表头定位: 表头行=' + ($hdrIdx + 1) + ' 分隔符=[' + $delimCh + '] 候选列数=' + $bestCols + ' 切分列数=' + $colCount)

    $dataStart = $hdrIdx + 1
    $guard2 = 0
    while ($dataStart -lt $hl.Length -and $guard2 -lt 30) {
        $guard2++
        $t2 = $hl[$dataStart]
        if ([string]::IsNullOrWhiteSpace($t2)) { $dataStart++; continue }
        $f0 = ([string]($t2.Split($delimCh)[0])).Trim().Trim('"')
        $num2 = 0.0
        if ([double]::TryParse($f0, [System.Globalization.NumberStyles]::Float, $inv, [ref]$num2)) { break }
        $dataStart++
    }

    # 表头列数少于数据行时按数据列数补齐（借鉴 35D：合并单元格/缺列名）
    if ($dataStart -lt $hl.Length) {
        $dcols = (Split-HeaderLine $hl[$dataStart] $delimCh).Length
        if ($dcols -gt $colCount) {
            Write-Log ('  表头列数(' + $colCount + ')少于数据列数(' + $dcols + ')，已补齐') 'WARN'
            $colCount = $dcols
        }
    }

    $cTime = Find-Col ([string]$Cfg.ColTime)
    $cTgt  = Find-Col ([string]$Cfg.ColTarget)
    $cCur  = Find-Col ([string]$Cfg.ColCurrent)
    $cOut  = Find-Col ([string]$Cfg.ColOutGear)
    $cAdj  = Find-Col ([string]$Cfg.ColAdjust)
    $cIn   = Find-Col ([string]$Cfg.ColInGear)
    Write-Log ('  ' + $fi.Name + ': 编码=' + $encInfo.Enc + ' 分隔符=[' + $delimCh + '] 表头行=' + ($hdrIdx + 1) + ' 数据起=' + ($dataStart + 1) + ' 列数=' + $colCount)
    Write-Log ('    列: time=' + ($cTime + 1) + ' 目标档=' + ($cTgt + 1) + ' 当前档=' + ($cCur + 1) + ' 摘档状态=' + ($cOut + 1) + ' 调速状态=' + ($cAdj + 1) + ' 进档状态=' + ($cIn + 1))
    if ($cTime -lt 0 -or $cTgt -lt 0 -or $cCur -lt 0 -or $cOut -lt 0 -or $cAdj -lt 0 -or $cIn -lt 0) {
        Write-Log ('  跳过（缺少必需列）: ' + $fi.Name) 'WARN'
        continue
    }

    [Core4]::MinPulseMs = [double]$Cfg.MinPhaseMs
    $r = [Core4]::Run($srcPath, $encInfo.EncObj, $dataStart, $delimCh, $cTime, $cTgt, $cCur, $cOut, $cAdj, $cIn, $fi.Name, $gearDict, [double]$Cfg.EventGap)
    foreach ($ev in $r.Events) { [void]$allEvents.Add($ev) }
    foreach ($pu in $r.Pulses) { [void]$allPulses.Add($pu) }
    foreach ($k in $r.BadVals.Keys) {
        if (-not $badVals.ContainsKey($k)) { $badVals[$k] = 0 }
        $badVals[$k] = [int]$badVals[$k] + [int]$r.BadVals[$k]
    }
    $badGear += [int]$r.BadGear
    $badStatus += [int]$r.BadStatus
    $dropNoPulse += [int]$r.DropNoPulse
    if ($r.Rows -gt 0) {
        [void]$fileInfo.Add(@{ Name = $fi.Name; Rows = [int]$r.Rows; T0 = [double]$r.TFirst; T1 = [double]$r.TLast })
        $nTotalRows += [int]$r.Rows
        Write-Log ('    行=' + $r.Rows + '  事件=' + $r.Events.Count + '  丢弃空跳变=' + [int]$r.DropNoPulse)
    } else {
        Write-Log ('    无有效数据行: ' + $fi.Name) 'WARN'
    }
}
Exit-Phase ('累计行 ' + $nTotalRows)

# ============================================================================
#  五、ANALYZE：档位标签与汇总
# ============================================================================
Enter-Phase 'ANALYZE'
function Get-GearText {
    param([int]$G)
    if ($G -eq -1) { return '倒档' }
    if ($G -eq 0) { return '空档' }
    if ($G -eq 1) { return '1档' }
    if ($G -eq 2) { return '2档' }
    return ('档' + [string]$G)
}
function Fmt-Ms {
    param([double]$Ms)
    if ($Ms -le 0.05) { return '/' }
    return [double][math]::Round($Ms, 1)
}
function Get-Stat3 {
    param($List)
    if ($null -eq $List -or $List.Count -eq 0) { return @('/', '/', '/') }
    $sum = 0.0; $mn = [double]::MaxValue; $mx = [double]::MinValue
    foreach ($v in $List) {
        $sum += [double]$v
        if ([double]$v -lt $mn) { $mn = [double]$v }
        if ([double]$v -gt $mx) { $mx = [double]$v }
    }
    return @([double][math]::Round($sum / $List.Count, 1), [double][math]::Round($mx, 1), [double][math]::Round($mn, 1))
}

$evList = New-Object System.Collections.ArrayList
foreach ($ev in $allEvents) {
    $fromLbl = Get-GearText ([int]$ev.FromG)
    $toLbl = Get-GearText ([int]$ev.ToG)
    # 三个阶段时间 = 各自状态信号 =1 的累计持续时间，不做间隙补齐、不分段
    $hasOut = ([double]$ev.DurOut -gt 0.05)
    $hasAdj = ([double]$ev.DurAdj -gt 0.05)
    $hasIn  = ([double]$ev.DurIn  -gt 0.05)
    [void]$evList.Add(@{
        File = [string]$ev.File; T0 = [double]$ev.T0; T1 = $(if ($ev.HasT1) { [double]$ev.T1 } else { $null })
        From = [int]$ev.FromG; To = [int]$ev.ToG
        Lbl = ($fromLbl + '→' + $toLbl)
        POut = $(if ($hasOut) { [double]$ev.DurOut } else { 0.0 })
        PAdj = $(if ($hasAdj) { [double]$ev.DurAdj } else { 0.0 })
        PIn  = $(if ($hasIn)  { [double]$ev.DurIn }  else { 0.0 })
        OccOutMs = @($ev.OccOut | ForEach-Object { [double]$_ * 1000.0 })
        OccAdjMs = @($ev.OccAdj | ForEach-Object { [double]$_ * 1000.0 })
        OccInMs  = @($ev.OccIn  | ForEach-Object { [double]$_ * 1000.0 })
        HasOut = $hasOut; HasAdj = $hasAdj; HasIn = $hasIn; Done = [bool]$ev.Done
        Retries = [int]$ev.Retries
        DupText = $(
            $parts = New-Object System.Collections.ArrayList
            $pairs = @(@('摘档', $ev.OccOut), @('调速', $ev.OccAdj), @('进档', $ev.OccIn))
            foreach ($pr in $pairs) {
                $nm = [string]$pr[0]; $lst = $pr[1]
                if ($null -ne $lst -and $lst.Count -gt 1) {
                    for ($oi = 0; $oi -lt $lst.Count; $oi++) {
                        [void]$parts.Add(($nm + [string]($oi + 1) + ':' + [string][math]::Round([double]$lst[$oi] * 1000.0, 1)))
                    }
                }
            }
            if ($parts.Count -gt 0) { ($parts -join ', ') } else { 'N' }
        )
    })
}
$incompleteCnt = 0
$sumExceed = 0
foreach ($ev in $evList) {
    if (-not $ev.Done) { $incompleteCnt++ }
    if ($null -ne $ev.T1) {
        $durMs2 = ([double]$ev.T1 - [double]$ev.T0) * 1000.0
        $s3 = [double]$ev.POut + [double]$ev.PAdj + [double]$ev.PIn
        if ($s3 -gt $durMs2 + 1.0) { $sumExceed++ }
    }
}
# ---- 异常事件：1<->2 档之间换挡，任一阶段超阈值 ----
$abnList = New-Object System.Collections.ArrayList
foreach ($ev in $evList) {
    $f2 = [int]$ev.From; $t2 = [int]$ev.To
    if (-not ((($f2 -eq 1) -and ($t2 -eq 2)) -or (($f2 -eq 2) -and ($t2 -eq 1)))) { continue }
    $why = New-Object System.Collections.ArrayList
    if ([double]$ev.POut -gt [double]$Cfg.AbnOutMs) { [void]$why.Add('摘档>' + $Cfg.AbnOutMs + 'ms') }
    if ([double]$ev.PAdj -gt [double]$Cfg.AbnAdjMs) { [void]$why.Add('调速>' + $Cfg.AbnAdjMs + 'ms') }
    if ([double]$ev.PIn  -gt [double]$Cfg.AbnInMs)  { [void]$why.Add('进档>' + $Cfg.AbnInMs + 'ms') }
    if ($why.Count -gt 0) {
        [void]$abnList.Add(@{ File = [string]$ev.File; T0 = [double]$ev.T0; T1 = $ev.T1
            Lbl = [string]$ev.Lbl; POut = [double]$ev.POut; PAdj = [double]$ev.PAdj; PIn = [double]$ev.PIn
            Why = ($why -join '; ') })
    }
}
Write-Log ('  异常事件(1<->2档超阈值): ' + $abnList.Count + ' 条')
Write-Log ('  有效事件: ' + $evList.Count + ' 条  未按终止状态关闭: ' + $incompleteCnt + ' 条')
Exit-Phase

# ============================================================================
#  六、WRITE：写 xlsx
# ============================================================================
Enter-Phase 'WRITE'
$pkg = New-Book -Path $OutFile -Names @('换挡事件', '状态分段', '汇总统计', '文件清单', '异常事件', '数据校验')
$sheetNo = 1

# ---- sheet1 换挡事件 ----
# 换挡事件表：与 Test 一致的重复标注格式，只保留摘档/调速/进档三个时间
# （不输出降扭/升扭、事件总时长、步骤序列、分段列）
$sh1 = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(6, 14, 12, 12, 12, 10, 10, 10, 30)
Add-SheetRow -Sheet $sh1 -Bold $true -Values @('序号', '文件', '起始(s)', '结束(s)', '档位切换', '摘档(ms)', '调速(ms)', '进档(ms)', '是否重复')
$seq = 0
foreach ($ev in $evList) {
    $seq++
    Add-SheetRow -Sheet $sh1 -Bold $false -Values @(
        [int]$seq, [string]$ev.File,
        [double][math]::Round([double]$ev.T0, 6),
        $(if ($null -ne $ev.T1) { [double][math]::Round([double]$ev.T1, 6) } else { '' }),
        [string]$ev.Lbl,
        (Fmt-Ms ([double]$ev.POut)), (Fmt-Ms ([double]$ev.PAdj)), (Fmt-Ms ([double]$ev.PIn)),
        [string]$ev.DupText
    )
}
Close-SheetXml -Sheet $sh1
$sheetNo++

# ---- sheet 状态分段：三个状态信号的每一段脉冲 + 该时刻的档位 ----
$shSeg = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(24, 14, 14, 12, 10, 10, 10)
Add-SheetRow -Sheet $shSeg -Bold $true -Values @('文件', '起始(s)', '结束(s)', '持续(ms)', '信号', '目标档', '当前档')
foreach ($pu in @($allPulses | Where-Object { (([double]$_.T1 - [double]$_.T0) * 1000.0) -ge [double]$Cfg.MinPhaseMs } | Sort-Object @{ Expression = { [string]$_.File } }, @{ Expression = { [double]$_.T0 } })) {
    $tgtTxt = if ([int]$pu.Tgt -eq [int]::MinValue) { '?' } else { Get-GearText ([int]$pu.Tgt) }
    $curTxt = if ([int]$pu.Cur -eq [int]::MinValue) { '?' } else { Get-GearText ([int]$pu.Cur) }
    Add-SheetRow -Sheet $shSeg -Bold $false -Values @(
        [string]$pu.File,
        [double][math]::Round([double]$pu.T0, 6),
        [double][math]::Round([double]$pu.T1, 6),
        [double][math]::Round(([double]$pu.T1 - [double]$pu.T0) * 1000.0, 1),
        [string]$pu.Kind,
        $tgtTxt, $curTxt
    )
}
Close-SheetXml -Sheet $shSeg
$sheetNo++

# ---- sheet2 汇总统计：只比较 1<->2 档相互转换，按文件类别（绿控 / merge）分组 ----
# 文件名含「绿控」-> 绿控类；其余（merge*.csv）-> merge 类
# 不再输出「按全部档位切换类型」的汇总块（倒档/空档等），只看 1档<->2档
$sh2 = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(14, 12, 8, 12, 12, 12, 12, 12, 12, 12, 12, 12)
Add-SheetRow -Sheet $sh2 -Bold $true -Values @('文件类别', '档位切换', '次数', '摘档_avg', '摘档_max', '摘档_min', '调速_avg', '调速_max', '调速_min', '进档_avg', '进档_max', '进档_min')

function Get-FileClass {
    param([string]$Name)
    if ($Name -like '*绿控*') { return '绿控' }
    # merge1 / merge2 两类：merge + 一位数字 / merge + 两位数字
    if ($Name -match '^merge(\d+)\.csv$') {
        if ($Matches[1].Length -ge 2) { return 'merge2' }
        return 'merge1'
    }
    if ($Name -like 'merge*') { return 'merge1' }
    return 'merge1'
}
function Write-CmpRow {
    param($Sheet, [string]$Cls, [string]$Lbl, $Evs)
    $oList = New-Object System.Collections.ArrayList
    $aList = New-Object System.Collections.ArrayList
    $iList = New-Object System.Collections.ArrayList
    $lim = [double]$Cfg.MaxPhaseMs
    foreach ($e in $Evs) {
        # 按"单次脉冲"统计：一次事件里重复出现多次的，每一次都算一个样本
        foreach ($v in $e.OccOutMs) { if ([double]$v -gt 0.05 -and [double]$v -le $lim) { [void]$oList.Add([double]$v) } }
        foreach ($v in $e.OccAdjMs) { if ([double]$v -gt 0.05 -and [double]$v -le $lim) { [void]$aList.Add([double]$v) } }
        foreach ($v in $e.OccInMs)  { if ([double]$v -gt 0.05 -and [double]$v -le $lim) { [void]$iList.Add([double]$v)  } }
    }
    $so = Get-Stat3 $oList; $sa = Get-Stat3 $aList; $si = Get-Stat3 $iList
    $vals = @($Cls, $Lbl, [int]@($Evs).Count)
    $vals += $so; $vals += $sa; $vals += $si
    Add-SheetRow -Sheet $Sheet -Bold $false -Values $vals
}

$cg = @{}
$cmpCnt = 0
foreach ($ev in $evList) {
    $f = [int]$ev.From; $t = [int]$ev.To
    if (-not ((($f -eq 1) -and ($t -eq 2)) -or (($f -eq 2) -and ($t -eq 1)))) { continue }
    $cmpCnt++
    $cls = Get-FileClass ([string]$ev.File)
    $k = $cls + '|' + [string]$ev.Lbl
    if (-not $cg.ContainsKey($k)) { $cg[$k] = @{ Cls = $cls; Lbl = [string]$ev.Lbl; List = (New-Object System.Collections.ArrayList) } }
    [void]$cg[$k].List.Add($ev)
}
foreach ($cls in @('绿控', 'merge1', 'merge2')) {
    foreach ($lbl in @('1档→2档', '2档→1档')) {
        $k = $cls + '|' + $lbl
        $lst = New-Object System.Collections.ArrayList
        if ($cg.ContainsKey($k)) { $lst = $cg[$k].List }
        Write-CmpRow $sh2 $cls $lbl $lst
    }
}
Write-Log ('  汇总统计(1<->2档) 事件数: ' + $cmpCnt + '  分组数=' + $cg.Count)
Close-SheetXml -Sheet $sh2
$sheetNo++

# ---- sheet3 文件清单 ----
$sh3 = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(34, 10, 14, 14, 12)
Add-SheetRow -Sheet $sh3 -Bold $true -Values @('文件', '行数', '起始(s)', '结束(s)', '时长(s)')
foreach ($f2 in $fileInfo) {
    Add-SheetRow -Sheet $sh3 -Bold $false -Values @([string]$f2.Name, [int]$f2.Rows, [double][math]::Round([double]$f2.T0, 3), [double][math]::Round([double]$f2.T1, 3), [double][math]::Round(([double]$f2.T1 - [double]$f2.T0), 3))
}
Close-SheetXml -Sheet $sh3
$sheetNo++

# ---- sheet 异常事件 ----
$shAbn = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(6, 24, 12, 12, 12, 10, 10, 10, 40)
Add-SheetRow -Sheet $shAbn -Bold $true -Values @('序号', '文件名', '起始(s)', '结束(s)', '换挡事件', '摘档(ms)', '调速(ms)', '进档(ms)', '异常项')
$abnSeq = 0
foreach ($a in $abnList) {
    $abnSeq++
    Add-SheetRow -Sheet $shAbn -Bold $false -Values @(
        [int]$abnSeq, [string]$a.File,
        [double][math]::Round([double]$a.T0, 6),
        $(if ($null -ne $a.T1) { [double][math]::Round([double]$a.T1, 6) } else { '' }),
        [string]$a.Lbl,
        (Fmt-Ms ([double]$a.POut)), (Fmt-Ms ([double]$a.PAdj)), (Fmt-Ms ([double]$a.PIn)),
        [string]$a.Why
    )
}
Close-SheetXml -Sheet $shAbn
$sheetNo++

# ---- sheet4 数据校验 ----
$sh4 = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(30, 24, 10)
Add-SheetRow -Sheet $sh4 -Bold $true -Values @('项目', '值')
Add-SheetRow -Sheet $sh4 -Bold $false -Values @('文件数', [int]$fileInfo.Count)
Add-SheetRow -Sheet $sh4 -Bold $false -Values @('累计数据行数', [int]$nTotalRows)
Add-SheetRow -Sheet $sh4 -Bold $false -Values @('换挡事件数', [int]$evList.Count)
Add-SheetRow -Sheet $sh4 -Bold $false -Values @('丢弃的纯档位跳变(次)', [int]$dropNoPulse)
Add-SheetRow -Sheet $sh4 -Bold $false -Values @('未识别档位取值(次)', [int]$badGear)
Add-SheetRow -Sheet $sh4 -Bold $false -Values @('未识别状态取值(次)', [int]$badStatus)
Add-SheetRow -Sheet $sh4 -Bold $false -Values @('未按终止状态关闭的事件', [int]$incompleteCnt)
Add-SheetRow -Sheet $sh4 -Bold $false -Values @('阶段合计超过事件时长(次)', [int]$sumExceed)
Add-SheetRow -Sheet $sh4 -Bold $false -Values @('异常事件(1<->2档超阈值)', [int]$abnList.Count)
Add-SheetRow -Sheet $sh4 -Bold $false -Values @('')
Add-SheetRow -Sheet $sh4 -Bold $true -Values @('未识别取值明细', '原始值', '次数')
if ($badVals.Count -eq 0) {
    Add-SheetRow -Sheet $sh4 -Bold $false -Values @('（无未识别取值）', '', '')
} else {
    foreach ($k in ($badVals.Keys | Sort-Object)) {
        $parts = $k.Split('|')
        $sig = $parts[0]; $raw = if ($parts.Length -gt 1) { $parts[1] } else { '' }
        Add-SheetRow -Sheet $sh4 -Bold $false -Values @([string]$sig, [string]$raw, [int]$badVals[$k])
    }
}
Close-SheetXml -Sheet $sh4

Close-Book $pkg
Exit-Phase

Write-Log ('完成: ' + $OutFile)
Write-Host ''
Write-Host ('  换挡事件: ' + $evList.Count + ' 条') -ForegroundColor Green
Write-Host ('  输出: ' + $OutFile) -ForegroundColor Cyan
