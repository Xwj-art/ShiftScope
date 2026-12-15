# ============================================================================
#  ShiftScope V2（35D T1 架构变种）—— 最简换挡事件提取
#
#  信号（CAN1::EP35D4_KL_V2）：
#    目标档   TS1_TC1_shiftgeartarget    -1/0/1/2
#    换挡步骤 TS5_TCU_Shift_exp_step     -1/0/1/2/3/4/5/6/7
#    当前档   TS6_TCU_motor_current_gear 0/1/2/9/10 等
#
#  事件判定：
#    T0 = 目标档发生变化
#    T1 = 当前档到达目标档（1档/2档/0空档；9=Gear11、10=Gear22 不算到位）
#    阶段耗时 = Shift_exp_step 处于 3/4/5/6/7 的累计时间
#
#  用法：
#    run.bat                     处理本目录全部 csv / ascii / txt
#    run.bat -InFile "D:\a.csv"  只处理一个文件
#    run.bat -NoTranscribe       输入已是明文
# ============================================================================
param(
    [string]$InFile = '',
    [string]$OutFile = '',
    [string]$LogFile = '',
    [string]$ConfigFile = '',
    [switch]$NoTranscribe,
    [switch]$KeepTemp,
    [switch]$NoProgress
)

$script:Ver = '2026-12-11.v2'
$ErrorActionPreference = 'Stop'
# PowerShell 5.1 必须显式加载压缩程序集（PowerShell 7 内置，会静默失败）
try { Add-Type -AssemblyName System.IO.Compression -ErrorAction SilentlyContinue } catch { }
try { Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue } catch { }
try { [Console]::OutputEncoding = [System.Text.Encoding]::GetEncoding(936) } catch { }
$utf8NoBom = New-Object System.Text.UTF8Encoding -ArgumentList $false
$utf8Bom = New-Object System.Text.UTF8Encoding -ArgumentList $true
$inv = [System.Globalization.CultureInfo]::InvariantCulture
$script:LogPath = ''
$script:Phase = 'INIT'
$tempFiles = New-Object System.Collections.ArrayList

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
#  解析内核（C#）
# ============================================================================
$script:CoreOk = $false
try {
    $coreSrc = @'
using System;
using System.Collections.Generic;
using System.IO;
using System.Text;

public class As2 {
    public string Name; public bool Ok; public string Detail;
    public As2(string n, bool o, string d) { Name = n; Ok = o; Detail = d; }
}

public class Seg2 {
    public string File;
    public int Val;
    public double T0, T1;
    public int Gear = int.MinValue;
    public int Tgt  = int.MinValue;
}

public class Ev2 {
    public string File;
    public double T0, T1;
    public int FromG = int.MinValue;   // 事件起点的当前档
    public int ToG = int.MinValue;     // 目标档
    public bool Arrived;               // 当前档是否到达目标
    public List<int> StepSeq = new List<int>();
    public Dictionary<int,double> StepDur = new Dictionary<int,double>();
    public List<string> RetryAt = new List<string>();   // 重复步骤的起始时刻
    public Dictionary<int,List<double>> StepOcc = new Dictionary<int,List<double>>();  // 每次出现
    public bool Retry;
}

public static class Parse2 {
    public static int Key(string s) {
        if (s == null) return int.MinValue;
        var t = s.Trim().Trim('"').Trim();
        if (t.Length == 0) return int.MinValue;
        bool neg = false;
        if (t[0] == '-') { neg = true; t = t.Substring(1); }
        else if (t[0] == '+') { t = t.Substring(1); }
        if (t.Length > 2 && t[0] == '0' && (t[1] == 'x' || t[1] == 'X')) {
            long v;
            if (long.TryParse(t.Substring(2), System.Globalization.NumberStyles.HexNumber, System.Globalization.CultureInfo.InvariantCulture, out v))
                return (int)(neg ? -v : v);
            return int.MinValue;
        }
        double d;
        if (double.TryParse(t, System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out d))
            return (int)(neg ? -d : d);
        return int.MinValue;
    }

    // 只切出需要的列，避免每行 Split 产生整行字段数组
    static void Pick(string line, char delim, int cTime, int cTgt, int cStep, int cCur,
        out string sTime, out string sTgt, out string sStep, out string sCur, out bool hasTime) {
        sTime = null; sTgt = null; sStep = null; sCur = null; hasTime = false;
        int col = 0, start = 0, len = line.Length;
        for (int i = 0; i <= len; i++) {
            if (i == len || line[i] == delim) {
                if (col == cTime) { sTime = line.Substring(start, i - start); hasTime = true; }
                if (col == cTgt)  sTgt  = line.Substring(start, i - start);
                if (col == cStep) sStep = line.Substring(start, i - start);
                if (col == cCur)  sCur  = line.Substring(start, i - start);
                col++; start = i + 1;
            }
        }
    }

    // 稳定档位：倒档(-1)、空档(0)、1档、2档；其余（9/10/-2 等）都是中间态
    static bool Stable(int g) { return g == -1 || g == 0 || g == 1 || g == 2; }

    static void AddDur(Ev2 ev, int step, double dur) {
        if (ev == null || step < 3 || step > 7 || dur <= 0) return;
        if (!ev.StepDur.ContainsKey(step)) ev.StepDur[step] = 0.0;
        ev.StepDur[step] += dur;
        if (!ev.StepOcc.ContainsKey(step)) ev.StepOcc[step] = new List<double>();
        ev.StepOcc[step].Add(dur);
        if (ev.StepSeq.Count == 0 || ev.StepSeq[ev.StepSeq.Count - 1] != step) ev.StepSeq.Add(step);
    }

    public static void Run(string path, Encoding enc, int skip, char delim,
        int cTime, int cTgt, int cStep, int cCur, string fileName, double eventGap,
        List<Ev2> events, List<Seg2> segments, List<As2> asserts,
        out int nRows, out double tFirst, out double tLast,
        out int nTgt, out int nStep, out int nCur,
        out Dictionary<int,int> tgtDist, out Dictionary<int,int> curDist)
    {
        nRows = 0; tFirst = double.NaN; tLast = double.NaN;
        nTgt = 0; nStep = 0; nCur = 0;
        tgtDist = new Dictionary<int,int>(); curDist = new Dictionary<int,int>();

        Ev2 ev = null;
        int lastTgt = int.MinValue;      // 最近稳定目标档
        int prevTgt = int.MinValue;      // 目标档变化前的值（无当前档时用作起点档）
        int lastGear = int.MinValue;     // 最近稳定当前档（用于分段显示）
        int fromGear = int.MinValue;     // 本次换挡的起点档（事件期间不更新）
        int curStep = int.MinValue;
        int stepOfEv = int.MinValue;
        double stepStart = 0.0;
        double lastTs = 0.0;
        double evZeroStart = 0.0;
        int pendingTgt = int.MinValue;
        bool pendingOpen = false;
        Seg2 seg = null;
        string lastTgtRaw = null, lastStepRaw = null, lastGearRaw = null;
        int lastTgtKey = int.MinValue, lastStepKey = int.MinValue, lastGearKey = int.MinValue;
        int runGearVal = int.MinValue, runGearCnt = 0;
        int runTgtVal = int.MinValue, runTgtCnt = 0;

        using (var sr = new StreamReader(path, enc, true, 1048576)) {
            for (int i = 0; i < skip; i++) { if (sr.EndOfStream) break; sr.ReadLine(); }
            while (!sr.EndOfStream) {
                var ln = sr.ReadLine();
                if (string.IsNullOrEmpty(ln)) continue;
                string sTime, sTgt, sStep, sCur; bool hasTime;
                Pick(ln, delim, cTime, cTgt, cStep, cCur, out sTime, out sTgt, out sStep, out sCur, out hasTime);
                if (!hasTime) continue;
                double ts;
                if (!double.TryParse(sTime.Trim(), System.Globalization.NumberStyles.Float,
                                     System.Globalization.CultureInfo.InvariantCulture, out ts)) continue;
                nRows++;
                if (double.IsNaN(tFirst)) tFirst = ts;
                tLast = ts;

                int tgt;
                if (sTgt == null) tgt = int.MinValue;
                else if (sTgt == lastTgtRaw) tgt = lastTgtKey;
                else { tgt = Key(sTgt); lastTgtRaw = sTgt; lastTgtKey = tgt; }
                int step;
                if (sStep == null) step = int.MinValue;
                else if (sStep == lastStepRaw) step = lastStepKey;
                else { step = Key(sStep); lastStepRaw = sStep; lastStepKey = step; }
                int gear;
                if (sCur == null) gear = int.MinValue;
                else if (sCur == lastGearRaw) gear = lastGearKey;
                else { gear = Key(sCur); lastGearRaw = sCur; lastGearKey = gear; }

                if (gear != int.MinValue) {
                    nCur++;
                    if (gear == runGearVal) runGearCnt++;
                    else {
                        if (runGearCnt > 0) { if (!curDist.ContainsKey(runGearVal)) curDist[runGearVal] = 0; curDist[runGearVal] += runGearCnt; }
                        runGearVal = gear; runGearCnt = 1;
                    }
                    if (Stable(gear)) {
                        lastGear = gear;
                        if (fromGear == int.MinValue) fromGear = gear;   // 文件起始档位
                    }
                }
                if (tgt != int.MinValue) {
                    nTgt++;
                    if (tgt == runTgtVal) runTgtCnt++;
                    else {
                        if (runTgtCnt > 0) { if (!tgtDist.ContainsKey(runTgtVal)) tgtDist[runTgtVal] = 0; tgtDist[runTgtVal] += runTgtCnt; }
                        runTgtVal = tgt; runTgtCnt = 1;
                    }
                    if (Stable(tgt)) {
                        if (lastTgt != int.MinValue && tgt != lastTgt) pendingTgt = tgt;   // 行末再处理
                        if (lastTgt == int.MinValue) lastTgt = tgt;
                        if (fromGear == int.MinValue) fromGear = tgt;
                    }
                }
                if (step != int.MinValue) { curStep = step;  nStep++; }

                if (curStep == int.MinValue) { lastTs = ts; continue; }

                // ---- 开事件：步骤 == 3（降扭）----
                if (ev == null && curStep >= 3 && curStep <= 6) {
                    // 档位一律以"目标档"为准（当前档会经过 N/Gear11 等中间态，不可靠）
                    int from = prevTgt;
                    if (from == int.MinValue) from = lastTgt;
                    ev = new Ev2 { File = fileName, T0 = ts, T1 = ts, FromG = from, ToG = lastTgt };
                    stepOfEv = curStep; stepStart = ts; evZeroStart = 0.0;
                }
                else if (ev == null && pendingOpen && curStep != stepOfEv) {
                    pendingOpen = false;
                    if (curStep >= 3 && curStep <= 6) {
                        int f2 = prevTgt; if (f2 == int.MinValue) f2 = lastTgt;
                        ev = new Ev2 { File = fileName, T0 = ts, T1 = ts, FromG = f2, ToG = lastTgt };
                        stepOfEv = curStep; stepStart = ts; evZeroStart = 0.0;
                    } else if (curStep < 3) {
                        stepOfEv = curStep;
                    }
                }
                else if (ev != null && curStep != stepOfEv) {
                    if (stepOfEv >= 3 && stepOfEv <= 7) AddDur(ev, stepOfEv, ts - stepStart);
                    // 目标为空档：摘档(4)结束即本次换挡结束
                    bool endAtDisengage = (ev.ToG == 0 && stepOfEv == 4 && curStep != 4);
                    stepOfEv = curStep;
                    stepStart = ts;
                    if (endAtDisengage) {
                        ev.T1 = ts; ev.Arrived = true;
                        events.Add(ev); ev = null; evZeroStart = 0.0;
                    }
                    else if (curStep < 3) {
                        // 步骤离开换挡区：先记下"归零时刻"，不立即结束（容差内可能继续）
                        if (evZeroStart == 0.0) evZeroStart = ts;
                    } else {
                        // 容差内又回到换挡步骤 => 间隙时间补给调速（5）
                        if (evZeroStart > 0.0) {
                            double gapMs = ts - evZeroStart;
                            if (gapMs <= eventGap) {
                                int tgtStep = 5;
                                if (ev.StepDur == null || !ev.StepDur.ContainsKey(5)) { tgtStep = stepOfEv; }
                                AddDur(ev, tgtStep, gapMs);
                            }
                            evZeroStart = 0.0;
                        }
                    }
                }

                // ---- 空闲期目标档变化 => 切分（避免两次换挡合并）----
                if (ev != null && evZeroStart > 0.0 && lastTgt != int.MinValue && lastTgt != ev.ToG) {
                    ev.T1 = evZeroStart;
                    ev.Arrived = true;
                    events.Add(ev);
                    if (ev.ToG != int.MinValue) { fromGear = ev.ToG; lastGear = ev.ToG; }
                    ev = null; stepOfEv = int.MinValue; evZeroStart = 0.0;
                }

                // ---- 归零超过容差 => 结束事件 ----
                if (ev != null && evZeroStart > 0.0 && (ts - evZeroStart) > eventGap) {
                    ev.T1 = evZeroStart;
                    ev.Arrived = true;
                    events.Add(ev);
                    if (ev.ToG != int.MinValue) { fromGear = ev.ToG; lastGear = ev.ToG; }
                    ev = null; stepOfEv = int.MinValue; evZeroStart = 0.0;
                }

                // ---- 行末：目标档变化处理 ----
                if (pendingTgt != int.MinValue) {
                    int newTgt = pendingTgt; pendingTgt = int.MinValue;
                    prevTgt = lastTgt;
                    if (ev != null) {
                        bool hasPhase = (ev.StepDur != null && ev.StepDur.Count > 0);
                        if (hasPhase) {
                            // 两次静态换挡挨得近：按目标档变化切分
                            ev.T1 = ts; ev.Arrived = true;
                            events.Add(ev); ev = null;
                            stepOfEv = int.MinValue; evZeroStart = 0.0;
                        } else {
                            ev.ToG = newTgt;   // 目标档晚到（同一动作）
                        }
                    }
                    lastTgt = newTgt;
                    pendingOpen = true;   // 等步骤真正切换到新动作再开事件
                }

                // ---- 状态分段（每段步骤的起止 + 当时的档位）----
                if (curStep != int.MinValue && (seg == null || seg.Val != curStep)) {
                    if (seg != null) { seg.T1 = ts; segments.Add(seg); }
                    int shown = lastGear;
                    if (shown == int.MinValue) shown = fromGear;
                    if (shown == int.MinValue) shown = lastTgt;
                    seg = new Seg2 { File = fileName, Val = curStep, T0 = ts, T1 = ts, Gear = shown, Tgt = lastTgt };
                }
                lastTs = ts;
            }
            if (runGearCnt > 0) { if (!curDist.ContainsKey(runGearVal)) curDist[runGearVal] = 0; curDist[runGearVal] += runGearCnt; }
            if (runTgtCnt > 0) { if (!tgtDist.ContainsKey(runTgtVal)) tgtDist[runTgtVal] = 0; tgtDist[runTgtVal] += runTgtCnt; }
        }
        if (seg != null) { seg.T1 = lastTs; segments.Add(seg); }
        // ---- 断言：档位初始化与事件档位 ----
        asserts.Add(new As2("A1 文件有数据行", nRows > 0, "行=" + nRows));
        asserts.Add(new As2("A2 初始当前档已确定", fromGear != int.MinValue || lastGear != int.MinValue,
            "fromGear=" + (fromGear == int.MinValue ? "未确定" : fromGear.ToString())));
        asserts.Add(new As2("A3 目标档读到稳定值", lastTgt != int.MinValue,
            "lastTgt=" + (lastTgt == int.MinValue ? "未确定" : lastTgt.ToString())));
        int badTo = 0; int sameGear = 0; string ex = "";
        foreach (var e in events) {
            if (!Stable(e.ToG)) badTo++;
            if (e.FromG == e.ToG) { sameGear++; if (ex == "") ex = "T0=" + e.T0.ToString("0.###") + " " + e.FromG + "→" + e.ToG; }
        }
        asserts.Add(new As2("A4 事件目标档均为稳定档", badTo == 0, "异常=" + badTo + "/" + events.Count));
        asserts.Add(new As2("A5 事件起止档位不相同", sameGear == 0,
            "相同档位事件=" + sameGear + "/" + events.Count + (ex == "" ? "" : "  例:" + ex)));
        if (ev != null) {
            if (stepOfEv >= 3 && stepOfEv <= 7) AddDur(ev, stepOfEv, (evZeroStart > 0 ? evZeroStart : lastTs) - stepStart);
            ev.T1 = (evZeroStart > 0) ? evZeroStart : lastTs;
            events.Add(ev);
        }
    }
}
'@
    Add-Type -TypeDefinition $coreSrc -Language CSharp -ErrorAction Stop
    $script:CoreOk = $true
} catch {
    Write-Log ('C# 内核编译失败: ' + $_.Exception.Message) 'ERROR'
}

# ============================================================================
#  配置
# ============================================================================
$Cfg = @{
    ColTime  = 'Time'
    ColTgt   = 'TS1_TC1_shiftgeartarget'
    ColStep  = 'TS5_TCU_Shift_exp_step'
    ColCur   = 'TS6_TCU_motor_current_gear'
    MinShiftMs = 30
    EventGap = 0.5
}

function Read-Config {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return }
    foreach ($line in [System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8)) {
        $l = $line.Trim()
        if ($l -eq '' -or $l.StartsWith('#')) { continue }
        $eq = $l.IndexOf('=')
        if ($eq -le 0) { continue }
        $k = $l.Substring(0, $eq).Trim()
        $v = $l.Substring($eq + 1).Trim()
        $hp = $v.IndexOf('#')
        if ($hp -ge 0) { $v = $v.Substring(0, $hp).Trim() }
        if ($Cfg.ContainsKey($k)) { $Cfg[$k] = $v }
    }
}

# 信号定义（用于输出「信号定义」sheet）
$SignalDef = @(
    @('目标档', 'TS1_TC1_shiftgeartarget', '-1 倒档 / 0 空档 / 1 一档 / 2 二档'),
    @('换挡步骤', 'TS5_TCU_Shift_exp_step', '仅统计 3 降扭 / 4 摘档 / 5 调速 / 6 进档 / 7 升扭；0/1/2/-1 不计'),
    @('当前档', 'TS6_TCU_motor_current_gear', '仅认稳定档：-1 倒档 / 0 空档 / 1 一档 / 2 二档；其余(9 Gear11、10 Gear22、-2 等)为中间态，忽略')
)

$StepName = @{
    -1 = '无效'; 0 = 'NO_Req'; 1 = 'Pre_change'; 2 = 'Req_change'
    3 = '降扭'; 4 = '摘档'; 5 = '调速'; 6 = '进档'; 7 = '升扭'
    8 = 'Req_CHANGE_comp'; 9 = 'Req_MCU_Contrl_Relea'
    10 = 'Req_OBD_static'; 11 = 'Req_OBD_IN_static'; 12 = 'Req_OBD_OUT_static'
    13 = '0xD(未定义)'
}
$GearName = @{ -4 = '无效'; -3 = '无效'; -2 = '无效'; -1 = '倒档'; 0 = '空档'; 1 = '1档'; 2 = '2档'; 3 = '3档'; 4 = '4档'; 5 = '5档'; 6 = 'D'; 7 = 'NN'; 8 = 'NP'; 9 = 'Gear11'; 10 = 'Gear22' }

function Get-StepName { param($v) if ($null -eq $v) { return '?' } $k = [int]$v; if ($StepName.ContainsKey($k)) { return [string]$StepName[$k] }; return ('步' + [string]$k) }
function Get-GearName2 { param($v) if ($null -eq $v) { return '?' } $k = [int]$v; if ($GearName.ContainsKey($k)) { return [string]$GearName[$k] }; return ('档' + [string]$k) }

# ============================================================================
#  文件枚举 / 主流程
# ============================================================================
if ($LogFile -eq '') { $LogFile = Join-Path $PSScriptRoot 'v2.log' }
$script:LogPath = $LogFile
try { [System.IO.File]::WriteAllText($script:LogPath, '', $utf8NoBom) } catch { }

Enter-Phase 'INIT'
Write-Log ('ShiftScope V2  ' + $script:Ver + '   PowerShell ' + $PSVersionTable.PSVersion.ToString())
# 运行环境自检（5.1 与 7 的差异最容易在这里踩坑）
if (-not ('System.IO.Compression.ZipArchive' -as [type])) { Fail '缺少 System.IO.Compression，无法写 xlsx' }
if (-not ('System.IO.Compression.ZipFile' -as [type])) { Fail '缺少 System.IO.Compression.FileSystem，无法写 xlsx' }
$cfgPath = if ($ConfigFile -ne '') { $ConfigFile } else { Join-Path $PSScriptRoot 'config.txt' }
Read-Config $cfgPath

if ($InFile -ne '') {
    $files = @((Resolve-Path -LiteralPath $InFile).Path)
} else {
    $files = @(Get-ChildItem -LiteralPath $PSScriptRoot -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '\.(csv|ascii|txt)$' -and $_.Name -notlike '*config*' -and $_.Name -notlike '*_plain*' -and $_.Name -notlike 'v2*' } |
        Sort-Object Name | ForEach-Object { $_.FullName })
}
if ($files.Count -eq 0) { Fail '目录里没有 csv/ascii/txt 数据文件' }
if ($OutFile -eq '') { $OutFile = Join-Path $PSScriptRoot '换挡事件_V2.xlsx' }

Write-Log ('待处理文件: ' + $files.Count + ' 个')

# ============================================================================
#  由「状态分段」组装换挡事件（每个文件单独调用）
# ============================================================================
function Build-Events {
    param($segsIn)
    $out = New-Object System.Collections.ArrayList
    $segRaw = @($segsIn | Sort-Object { [double]$_.T0 })
    if ($segRaw.Count -eq 0) { return $out }

    # 预处理：步骤归零且短于 EventGap 的碎段并入上一段（消除单点毛刺）
    $segSorted = New-Object System.Collections.ArrayList
    $gapMs = [double]$Cfg.EventGap * 1000.0
    foreach ($sg0 in $segRaw) {
        $isZero = ([int]$sg0.Val -lt 3)
        $durMs = ([double]$sg0.T1 - [double]$sg0.T0) * 1000.0
        if ($isZero -and $durMs -le $gapMs -and $segSorted.Count -gt 0) {
            $pv = $segSorted[$segSorted.Count - 1]
            if ([int]$pv.Val -ge 3) { $pv.T1 = $sg0.T1; continue }
        }
        [void]$segSorted.Add(@{ File=$sg0.File; Val=[int]$sg0.Val; T0=[double]$sg0.T0; T1=[double]$sg0.T1; Gear=$sg0.Gear; Tgt=$sg0.Tgt })
    }

    # 目标档变化时间线（用于确定 from）
    $tgtChanges = New-Object System.Collections.ArrayList
    $lastT = [int]::MinValue
    foreach ($sg in $segSorted) {
        if ($sg.Tgt -ne [int]::MinValue -and $sg.Tgt -ne $lastT) {
            [void]$tgtChanges.Add(@($sg.Tgt, [double]$sg.T0)); $lastT = [int]$sg.Tgt
        }
    }
    $prevTargetFn = {
        param($T, $CurTgt)
        $p = [int]::MinValue
        foreach ($tc in $tgtChanges) {
            if ([double]$tc[1] -lt $T) { if ([int]$tc[0] -ne $CurTgt) { $p = [int]$tc[0] } } else { break }
        }
        return $p
    }

    $prevTo = [int]::MinValue
    $lastIdleGear = [int]::MinValue   # 换挡前稳定时的当前档（用于初始化第一个事件）
    $cur = $null
    for ($i = 0; $i -lt $segSorted.Count; $i++) {
        $sg = $segSorted[$i]
        $step = [int]$sg.Val
        $nextStep = if ($i + 1 -lt $segSorted.Count) { [int]$segSorted[$i + 1].Val } else { 0 }

        if ($null -eq $cur) {
            if ($step -ge 3 -and $step -le 6) {
                $toT = [int]$sg.Tgt
                $fromT = [int](& $prevTargetFn ([double]$sg.T0) $toT)
                $cur = @{ File=[string]$sg.File; T0=[double]$sg.T0; T1=[double]$sg.T0
                          FromG=$fromT; ToG=$toT; TgtStart=$toT; TgtEnd=$toT; TgtCore=$toT
                          Dur=@{}; Seq=New-Object System.Collections.ArrayList; Occ=@{} }
            } else {
                if ([int]$sg.Gear -ne [int]::MinValue) { $lastIdleGear = [int]$sg.Gear }
                continue
            }
        }

        if ($sg.Tgt -ne [int]::MinValue) { $cur.TgtEnd = [int]$sg.Tgt }
        # 换挡"过程"中的目标档（3~6 阶段，不含升扭）——终点档应以它为准
        if ($step -ge 3 -and $step -le 6 -and $sg.Tgt -ne [int]::MinValue) { $cur.TgtCore = [int]$sg.Tgt }
        if ($step -ge 3 -and $step -le 7) {
            $d = ([double]$sg.T1 - [double]$sg.T0) * 1000.0
            if ($d -lt 0) { $d = 0 }
            if (-not $cur.Dur.ContainsKey($step)) { $cur.Dur[$step] = 0.0; $cur.Occ[$step] = New-Object System.Collections.ArrayList }
            $cur.Dur[$step] = [double]$cur.Dur[$step] + $d
            [void]$cur.Occ[$step].Add($d)
            $nm = Get-StepName $step
            if ($cur.Seq.Count -eq 0 -or $cur.Seq[$cur.Seq.Count - 1] -ne $nm) { [void]$cur.Seq.Add($nm) }
        }

        $endNow = $false
        if ($step -eq 7 -and $nextStep -ne 7) { $endNow = $true }
        elseif ($nextStep -lt 3) { $endNow = $true }

        if ($endNow) {
            if ($cur.Seq.Count -gt 0) {
                $cur.T1 = [double]$sg.T1

                # ---- 档位：终点档由"动作"决定，而不是看升扭那一刻的目标 ----
                #   有进档(6) => 这是一次"挂档"动作，终点 = 目标档
                #   无进档(6)（只有降扭/摘档）=> 这是"摘到空档"，终点 = 空档
                $tCore = if ($cur.TgtCore -ne [int]::MinValue) { [int]$cur.TgtCore } else { [int]$cur.TgtStart }
                $tStart = [int]$cur.TgtStart
                $hasEngage = $false
                foreach ($k3 in $cur.Dur.Keys) { if ([int]$k3 -eq 6) { $hasEngage = $true } }
                if ($hasEngage) { $cur.ToG = $tCore } else { $cur.ToG = 0 }
                # 起始档 = 上一次事件结束后的当前档（链式）；
                # 第一个事件用"换挡前稳定时的当前档"，且当时 current 与 target 相等
                if ($prevTo -ne [int]::MinValue) {
                    $cur.FromG = $prevTo
                } elseif ($lastIdleGear -ne [int]::MinValue) {
                    $cur.FromG = $lastIdleGear
                } else {
                    $pf = [int](& $prevTargetFn ([double]$cur.T0) $cur.ToG)
                    $cur.FromG = if ($pf -ne [int]::MinValue) { $pf } else { $tStart }
                }
                $prevTo = $cur.ToG

                # ---- 间隙补进调速(5)，保证 时长 = 各段之和 ----
                $sumMs = 0.0
                foreach ($k in $cur.Dur.Keys) { $sumMs += [double]$cur.Dur[$k] }
                $gapMs2 = (([double]$cur.T1 - [double]$cur.T0) * 1000.0) - $sumMs
                if ($gapMs2 -gt 0.1) {
                    if (-not $cur.Dur.ContainsKey(5)) { $cur.Dur[5] = 0.0; $cur.Occ[5] = New-Object System.Collections.ArrayList }
                    $cur.Dur[5] = [double]$cur.Dur[5] + $gapMs2
                    [void]$cur.Occ[5].Add($gapMs2)
                    if ($cur.Seq -notcontains '调速') { [void]$cur.Seq.Add('调速') }
                }

                # 不做"同档续段合并"：升扭就是终点，两段必须分开
                #（合并会把下一次换挡的降扭吃掉，导致升扭跑到序列中间）
                [void]$out.Add($cur)
            }
            $cur = $null
        }
    }
    return $out
}

Enter-Phase 'PARSE'
$allEvents = New-Object System.Collections.ArrayList
$allSegs = New-Object System.Collections.ArrayList
$fileInfo = New-Object System.Collections.ArrayList

foreach ($fp in $files) {
    $fi = New-Object System.IO.FileInfo -ArgumentList $fp
    Write-Log ('  ' + $fi.Name + '  (' + [math]::Round($fi.Length/1MB,2) + ' MB)')

    $srcPath = $fp
    if (-not $NoTranscribe -and -not (Test-IsPlainText $fp)) {
        $tmpRoot = $env:TEMP; if ([string]::IsNullOrWhiteSpace($tmpRoot)) { $tmpRoot = [System.IO.Path]::GetTempPath() }
        $plainPath = Join-Path $tmpRoot ('v2_' + $fi.BaseName + '_plain.dat')
        $stale = @(Get-Process -Name EXCEL -ErrorAction SilentlyContinue)
        if ($stale.Count -gt 0) {
            Write-Log ('  清理残留 EXCEL.EXE: ' + $stale.Count + ' 个') 'WARN'
            foreach ($sp in $stale) { try { Stop-Process -Id $sp.Id -Force -ErrorAction Stop } catch { } }
            Start-Sleep -Milliseconds 1200
        }
        if (Test-Path -LiteralPath $plainPath) { try { Remove-Item -LiteralPath $plainPath -Force } catch { } }
        Invoke-ExcelTranscribe $fp $plainPath
        if (-not (Test-Path -LiteralPath $plainPath)) { Fail ('转写未生成文件: ' + $plainPath) }
        $srcPath = $plainPath
        [void]$tempFiles.Add($plainPath)
        Write-Log '  已转写为明文'
    }

    $encInfo = Get-EncInfo $srcPath
    $lines = @()
    $headSr = New-Object System.IO.StreamReader($srcPath, $encInfo.EncObj, $true, 1048576)
    try { for ($i = 0; $i -lt 200 -and -not $headSr.EndOfStream; $i++) { $lines += $headSr.ReadLine() } }
    finally { $headSr.Close() }
    if ($lines.Length -lt 2) { Write-Log '  跳过（行数不足）' 'WARN'; continue }

    $delim = Detect-Delim $lines[0]
    $hdrIdx = -1
    for ($i = 0; $i -lt [math]::Min(30, $lines.Length); $i++) {
        if ($lines[$i] -eq '') { continue }
        $parts = Split-CsvLine $lines[$i] $delim
        $f0 = ([string]$parts[0]).Trim().Trim('"')
        if ($f0 -match '^Time' -or $f0 -ieq 'time') { $hdrIdx = $i; break }
    }
    if ($hdrIdx -lt 0) { $hdrIdx = 0 }
    $delimCh = [char]$delim
    $header = Split-CsvLine $lines[$hdrIdx] $delimCh
    $colCount = $header.Length
    $dataStart = $hdrIdx + 1

    function Find-Col2 { param([string]$Key)
        if ([string]::IsNullOrWhiteSpace($Key)) { return -1 }
        for ($ci = 0; $ci -lt $colCount; $ci++) {
            if (([string]$header[$ci]).Trim().IndexOf($Key, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) { return $ci }
        }
        return -1
    }
    $cTime = Find-Col2 $Cfg.ColTime
    $cTgt  = Find-Col2 $Cfg.ColTgt
    $cStep = Find-Col2 $Cfg.ColStep
    $cCur  = Find-Col2 $Cfg.ColCur
    Write-Log ('  列定位: time=' + $cTime + ' 目标=' + $cTgt + ' 步骤=' + $cStep + ' 当前=' + $cCur + '  (共' + $colCount + '列)')
    if ($cTgt -lt 0) { Write-Log ('  ! 未找到目标档列: ' + $Cfg.ColTgt) 'WARN'; continue }

    $evs = New-Object 'System.Collections.Generic.List[Ev2]'
    $segs = New-Object 'System.Collections.Generic.List[Seg2]'
    $asr = New-Object 'System.Collections.Generic.List[As2]'
    $nRows = 0; [double]$tFirst = 0; [double]$tLast = 0
    $nTgt = 0; $nStep = 0; $nCur = 0; $tgtDist = $null; $curDist = $null

    [Parse2]::Run($srcPath, $encInfo.EncObj, $dataStart, $delimCh, $cTime, $cTgt, $cStep, $cCur, $fi.Name, [double]$Cfg.EventGap,
        $evs, $segs, $asr, [ref]$nRows, [ref]$tFirst, [ref]$tLast, [ref]$nTgt, [ref]$nStep, [ref]$nCur, [ref]$tgtDist, [ref]$curDist)

    $tgtTxt = if ($null -ne $tgtDist) { (($tgtDist.Keys | Sort-Object) | ForEach-Object { [string]$_ + '×' + [string]$tgtDist[$_] }) -join '  ' } else { '' }
    $curTxt = if ($null -ne $curDist) { (($curDist.Keys | Sort-Object) | ForEach-Object { [string]$_ + '×' + [string]$curDist[$_] }) -join '  ' } else { '' }
    Write-Log ('  行=' + $nRows + '  事件=' + $evs.Count)
    Write-Log ('  目标档取值: ' + $tgtTxt)
    Write-Log ('  当前档取值: ' + $curTxt)


    foreach ($sg in $segs) { [void]$allSegs.Add($sg) }
    # 本文件的事件单独组装，绝不与其他文件混合
    $fileEvs = Build-Events $segs
    foreach ($fe in $fileEvs) { [void]$allEvents.Add($fe) }
    foreach ($a in $asr) {
        $lvl = if ($a.Ok) { 'INFO' } else { 'WARN' }
        Write-Log ('  [断言' + $(if ($a.Ok) { 'PASS' } else { 'FAIL' }) + '] ' + $a.Name + '  (' + $a.Detail + ')') $lvl
    }
    [void]$fileInfo.Add(@{ Name = $fi.Name; Rows = $nRows; T0 = $tFirst; T1 = $tLast; Enc = $encInfo.Enc })
}

# ============================================================================
# ============================================================================
#  写 xlsx（6 个 sheet：事件/状态分段/汇总统计/过程耗时/信号定义/文件清单）
# ============================================================================
Enter-Phase 'WRITE'
$pkg = New-Book -Path $OutFile -Names @('换挡事件', '状态分段', '汇总统计', '过程耗时汇总', '换挡性能', '信号定义', '文件清单')
$sheetNo = 1

$sh1 = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(6,14,12,12,10,12,30,10,10,10,10,10,34)
Add-SheetRow -Sheet $sh1 -Bold $true -Values @('序号','文件','起始(s)','结束(s)','时长(ms)','档位切换','步骤序列','降扭(ms)','摘档(ms)','调速(ms)','进档(ms)','升扭(ms)','是否重复')
$sheetNo++
$idx = 0
$evOrdered = @($allEvents | Sort-Object @{ Expression = { [string]$_.File } }, @{ Expression = { [double]$_.T0 } })
Write-Log ('  事件排序校验: 文件块=' + (($evOrdered | ForEach-Object { [string]$_.File } | Select-Object -Unique).Count) + ' 条数=' + $evOrdered.Count)
foreach ($e in $evOrdered) {
    $idx++
    $dur = ([double]$e.T1 - [double]$e.T0) * 1000.0
    if ($dur -lt 0) { $dur = 0 }
    $seq = if ($e.Seq.Count -gt 0) { ($e.Seq -join '→') } else { '/' }
    $d3 = 0.0; $d4 = 0.0; $d5 = 0.0; $d6 = 0.0; $d7 = 0.0
    foreach ($k in $e.Dur.Keys) {
        switch ([int]$k) { 3 { $d3 = [double]$e.Dur[$k] } 4 { $d4 = [double]$e.Dur[$k] } 5 { $d5 = [double]$e.Dur[$k] } 6 { $d6 = [double]$e.Dur[$k] } 7 { $d7 = [double]$e.Dur[$k] } }
    }
    $pair = $(if ($e.FromG -ne [int]::MinValue) { Get-GearName2 $e.FromG } else { '?' }) + '→' +
            $(if ($e.ToG -ne [int]::MinValue) { Get-GearName2 $e.ToG } else { '?' })
    Add-SheetRow -Sheet $sh1 -Bold $false -Values @(
        [int]$idx, [string]$e.File,
        [double][math]::Round([double]$e.T0, 6), [double][math]::Round([double]$e.T1, 6),
        [double][math]::Round($dur, 1), $pair, $seq,
        $(if ($d3 -gt 0) { [double][math]::Round($d3, 1) } else { '/' }),
        $(if ($d4 -gt 0) { [double][math]::Round($d4, 1) } else { '/' }),
        $(if ($d5 -gt 0) { [double][math]::Round($d5, 1) } else { '/' }),
        $(if ($d6 -gt 0) { [double][math]::Round($d6, 1) } else { '/' }),
        $(if ($d7 -gt 0) { [double][math]::Round($d7, 1) } else { '/' }),
        $(if ($null -ne $e.Occ) {
            $parts = New-Object System.Collections.ArrayList
            foreach ($k in ($e.Occ.Keys | Sort-Object)) {
                $lst = $e.Occ[$k]
                if ($lst.Count -gt 1) {
                    for ($oi = 0; $oi -lt $lst.Count; $oi++) {
                        [void]$parts.Add((Get-StepName $k) + [string]($oi + 1) + ':' + [math]::Round([double]$lst[$oi], 1))
                    }
                }
            }
            if ($parts.Count -gt 0) { ($parts -join ', ') } else { 'N' }
        } else { 'N' })
    )
}
Close-SheetXml -Sheet $sh1

$shS = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(8,16,12,12,11,8,12,10,10)
Add-SheetRow -Sheet $shS -Bold $true -Values @('桥','文件','起始(s)','结束(s)','持续(ms)','状态值','含义','当前档','目标档')
$sheetNo++
foreach ($sg in ($allSegs | Sort-Object File, { [double]$_.T0 })) {
    $d = ([double]$sg.T1 - [double]$sg.T0) * 1000.0
    if ($d -lt 0) { $d = 0 }
    Add-SheetRow -Sheet $shS -Bold $false -Values @(
        '中桥', [string]$sg.File,
        [double][math]::Round([double]$sg.T0, 6), [double][math]::Round([double]$sg.T1, 6),
        [double][math]::Round($d, 1), [int]$sg.Val,
        (Get-StepName $sg.Val),
        $(if ($sg.Gear -ne [int]::MinValue) { Get-GearName2 $sg.Gear } else { '/' }),
        $(if ($sg.Tgt  -ne [int]::MinValue) { Get-GearName2 $sg.Tgt }  else { '/' })
    )
}
Close-SheetXml -Sheet $shS

$shSum = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(22,18)
Add-SheetRow -Sheet $shSum -Bold $true -Values @('项目','数值')
$sheetNo++
$evCount = $allEvents.Count
$durs = @($allEvents | ForEach-Object { ([double]$_.T1 - [double]$_.T0) * 1000.0 })
$dAvg = if ($durs.Count -gt 0) { ($durs | Measure-Object -Average).Average } else { 0 }
$dMax = if ($durs.Count -gt 0) { ($durs | Measure-Object -Maximum).Maximum } else { 0 }
$dMin = if ($durs.Count -gt 0) { ($durs | Measure-Object -Minimum).Minimum } else { 0 }
$retryCnt = 0
foreach ($e0 in $allEvents) {
    foreach ($kk in $e0.Occ.Keys) { if ($e0.Occ[$kk].Count -gt 1) { $retryCnt++; break } }
}
$pairCnt = @{}
foreach ($e in $allEvents) {
    $k = $(if ($e.FromG -ne [int]::MinValue) { Get-GearName2 $e.FromG } else { '?' }) + '→' +
         $(if ($e.ToG -ne [int]::MinValue) { Get-GearName2 $e.ToG } else { '?' })
    if (-not $pairCnt.ContainsKey($k)) { $pairCnt[$k] = 0 }
    $pairCnt[$k]++
}
$pairTxt = (($pairCnt.Keys | Sort-Object) | ForEach-Object { $_ + '×' + $pairCnt[$_] }) -join '  '
function Add-Sum { param($a,$b) Add-SheetRow -Sheet $shSum -Bold $false -Values @($a, $b) }
Add-Sum '文件数' ([string]$fileInfo.Count)
Add-Sum '累计数据行' ([string]($fileInfo | ForEach-Object { [int]$_.Rows } | Measure-Object -Sum).Sum)
Add-Sum '换挡事件数' ([string]$evCount)
Add-Sum '平均时长(ms)' ([string][math]::Round($dAvg, 1))
Add-Sum '最长时长(ms)' ([string][math]::Round($dMax, 1))
Add-Sum '最短时长(ms)' ([string][math]::Round($dMin, 1))
Add-Sum '含重试事件数' ([string]$retryCnt)
Add-Sum '档位切换分布' $pairTxt
Close-SheetXml -Sheet $shSum

$shPh = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(26,12,10,12,12,12)
Add-SheetRow -Sheet $shPh -Bold $true -Values @('文件','步骤','次数','平均(ms)','最大(ms)','最小(ms)')
$sheetNo++
# 按【文件】分组；同一事件里重复出现某步骤，按出现次数分别计数
$byFileEv = @{}
foreach ($e in $allEvents) {
    $f = [string]$e.File
    if (-not $byFileEv.ContainsKey($f)) { $byFileEv[$f] = New-Object System.Collections.ArrayList }
    [void]$byFileEv[$f].Add($e)
}
foreach ($f in ($byFileEv.Keys | Sort-Object)) {
    foreach ($sp in @(3,4,5,6,7)) {
        $vals = New-Object System.Collections.ArrayList
        foreach ($e in $byFileEv[$f]) {
            if ($null -ne $e.Occ -and $e.Occ.ContainsKey($sp)) {
                foreach ($dv in $e.Occ[$sp]) { [void]$vals.Add([double]$dv) }
            }
        }
        if ($vals.Count -eq 0) {
            Add-SheetRow -Sheet $shPh -Bold $false -Values @($f, (Get-StepName $sp), 0, '/', '/', '/')
        } else {
            $a = ($vals | Measure-Object -Average).Average
            $mx = ($vals | Measure-Object -Maximum).Maximum
            $mn = ($vals | Measure-Object -Minimum).Minimum
            Add-SheetRow -Sheet $shPh -Bold $false -Values @($f, (Get-StepName $sp), $vals.Count,
                [double][math]::Round($a,1), [double][math]::Round($mx,1), [double][math]::Round($mn,1))
        }
    }
}
Close-SheetXml -Sheet $shPh

# ---------- 换挡性能（按文件）----------
$shPerf = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(26,10,12,12,12,12,12,12)
Add-SheetRow -Sheet $shPerf -Bold $true -Values @('文件','事件数','平均时长(ms)','最长(ms)','最短(ms)','总时长(s)','含重复事件','平均单段合计(ms)')
$sheetNo++
foreach ($f in ($byFileEv.Keys | Sort-Object)) {
    $evs = @($byFileEv[$f])
    $ds = @($evs | ForEach-Object { ([double]$_.T1 - [double]$_.T0) * 1000.0 })
    $cnt = $ds.Count
    $avg = if ($cnt -gt 0) { ($ds | Measure-Object -Average).Average } else { 0 }
    $mx = if ($cnt -gt 0) { ($ds | Measure-Object -Maximum).Maximum } else { 0 }
    $mn = if ($cnt -gt 0) { ($ds | Measure-Object -Minimum).Minimum } else { 0 }
    $tot = if ($cnt -gt 0) { ($ds | Measure-Object -Sum).Sum } else { 0 }
    $rep = 0
    foreach ($e in $evs) {
        foreach ($k in $e.Occ.Keys) { if ($e.Occ[$k].Count -gt 1) { $rep++; break } }
    }
    $coreSum = 0.0
    foreach ($e in $evs) { foreach ($k in @(3,4,5,6)) { if ($e.Dur.ContainsKey($k)) { $coreSum += [double]$e.Dur[$k] } } }
    $coreAvg = if ($cnt -gt 0) { $coreSum / $cnt } else { 0 }
    Add-SheetRow -Sheet $shPerf -Bold $false -Values @($f, $cnt,
        [double][math]::Round($avg,1), [double][math]::Round($mx,1), [double][math]::Round($mn,1),
        [double][math]::Round($tot/1000.0,2), $rep, [double][math]::Round($coreAvg,1))
}
Close-SheetXml -Sheet $shPerf

$sh2 = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(12,34,90)
Add-SheetRow -Sheet $sh2 -Bold $true -Values @('用途','信号','取值定义')
$sheetNo++
foreach ($d in $SignalDef) { Add-SheetRow -Sheet $sh2 -Bold $false -Values @($d[0], $d[1], $d[2]) }
Add-SheetRow -Sheet $sh2 -Bold $false -Values @('事件起点', 'TS5_TCU_Shift_exp_step', '步骤进入 3（降扭）的那一刻')
Add-SheetRow -Sheet $sh2 -Bold $false -Values @('事件终点', 'TS5_TCU_Shift_exp_step', '步骤离开 7（升扭）或回到 0 的那一刻')
Add-SheetRow -Sheet $sh2 -Bold $false -Values @('阶段耗时', 'TS5_TCU_Shift_exp_step', '3/4/5/6/7 各自累计时长')
Add-SheetRow -Sheet $sh2 -Bold $false -Values @('档位切换', '以上两个信号', '取事件开始时的最近稳定当前档 → 最近稳定目标档；事件结束后当前档更新为目标档')
Add-SheetRow -Sheet $sh2 -Bold $false -Values @('中间态', 'TS6_TCU_motor_current_gear', '9 Gear11 / 10 Gear22 / -2 等一律忽略，不参与档位更新')
Close-SheetXml -Sheet $sh2

$sh3 = Open-SheetXml -Pkg $pkg -Name ('xl/worksheets/sheet' + $sheetNo + '.xml') -Widths @(24,12,13,13,10)
Add-SheetRow -Sheet $sh3 -Bold $true -Values @('文件','行数','起始(s)','结束(s)','编码')
$sheetNo++
foreach ($f in $fileInfo) {
    Add-SheetRow -Sheet $sh3 -Bold $false -Values @(
        [string]$f.Name, [int]$f.Rows,
        [double][math]::Round([double]$f.T0, 3), [double][math]::Round([double]$f.T1, 3), [string]$f.Enc)
}
Close-SheetXml -Sheet $sh3



Close-Book -Pkg $pkg
Write-Log ('输出: ' + $OutFile + '   事件数=' + $allEvents.Count)

if (-not $KeepTemp) {
    foreach ($tp in $tempFiles) { try { if (Test-Path -LiteralPath $tp) { Remove-Item -LiteralPath $tp -Force } } catch { } }
}
Write-Log '完成'
