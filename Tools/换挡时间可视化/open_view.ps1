# ============================================================================
#  打开换挡时间可视化页面
#    · 不传参数：直接打开 index.html，在页面里手动选择 xlsx
#    · 传入 -ListFile（Unicode 文本，每行一个 xlsx 完整路径）：
#      把所选 xlsx 嵌入页面并自动加载，打开即可看到图；多个时可在页面切换
#    · 兼容 -Xlsx 单个文件
# ============================================================================
param(
    [string]$ListFile = '',
    [string]$Xlsx = '',
    [switch]$NoOpen
)

$ErrorActionPreference = 'Stop'
$dir = $PSScriptRoot
$index = Join-Path $dir 'index.html'
if (-not (Test-Path -LiteralPath $index -PathType Leaf)) {
    Write-Host ('找不到可视化页面: ' + $index) -ForegroundColor Red
    exit 1
}

function Start-Html {
    param([string]$Path)
    if ($NoOpen) { Write-Host ('页面已生成: ' + $Path); return }
    $launched = $false
    if ($PSVersionTable.PSVersion.Major -ge 6 -and $IsMacOS) {
        try { & open $Path; $launched = $true } catch { }
    } else {
        # 第一层：直接用默认程序打开 html
        try {
            Start-Process -FilePath $Path -ErrorAction Stop | Out-Null
            $launched = $true
        } catch {
            # 第二层：回退到 explorer.exe
            try {
                Start-Process -FilePath 'explorer.exe' -ArgumentList ('"' + $Path + '"') -ErrorAction Stop | Out-Null
                $launched = $true
            } catch { }
        }
    }
    if (-not $launched) {
        Write-Host ('打开可视化页面失败，请手动打开：' + $Path) -ForegroundColor Red
        exit 1
    }
}

function Esc-Js {
    param([string]$S)
    if ($null -eq $S) { return '' }
    return $S.Replace('\', '\\').Replace('"', '\"').Replace('<', '\u003c').Replace("`r", '').Replace("`n", ' ')
}

# ---- 收集要嵌入的 xlsx -------------------------------------------------------
$paths = New-Object 'System.Collections.Generic.List[string]'
if (-not [string]::IsNullOrWhiteSpace($ListFile)) {
    if (-not (Test-Path -LiteralPath $ListFile -PathType Leaf)) {
        Write-Host ('找不到文件列表: ' + $ListFile) -ForegroundColor Red
        exit 1
    }
    $lines = @(Get-Content -LiteralPath $ListFile -Encoding Unicode | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })
    foreach ($ln in $lines) {
        if (Test-Path -LiteralPath $ln -PathType Leaf) { $paths.Add((Resolve-Path -LiteralPath $ln).Path) }
        else { Write-Host ('跳过（文件不存在）: ' + $ln) -ForegroundColor Yellow }
    }
} elseif (-not [string]::IsNullOrWhiteSpace($Xlsx)) {
    if (-not (Test-Path -LiteralPath $Xlsx -PathType Leaf)) {
        Write-Host ('找不到 xlsx 文件: ' + $Xlsx) -ForegroundColor Red
        exit 1
    }
    $paths.Add((Resolve-Path -LiteralPath $Xlsx).Path)
}

if ($paths.Count -eq 0) {
    Start-Html $index
    exit 0
}

$totalBytes = 0L
foreach ($p in $paths) { $totalBytes += (Get-Item -LiteralPath $p).Length }
if ($totalBytes -gt 83886080) {
    # 超过 80MB 不嵌入，直接打开普通页面手动选择
    Write-Host '所选 xlsx 合计较大，改为打开普通页面手动选择。' -ForegroundColor Yellow
    Start-Html $index
    exit 0
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$html = [System.IO.File]::ReadAllText($index, $utf8NoBom)
if ($html.IndexOf('window.__AUTO_XLSX_LIST') -lt 0 -or $html.IndexOf('function showAutoBook') -lt 0) {
    Write-Host 'index.html 版本不支持自动加载，已打开普通页面。' -ForegroundColor Yellow
    Start-Html $index
    exit 0
}

# ---- 组装注入脚本 -----------------------------------------------------------
$items = @()
foreach ($p in $paths) {
    $bytes = [System.IO.File]::ReadAllBytes($p)
    $b64 = [Convert]::ToBase64String($bytes)
    $nameJs = Esc-Js ([System.IO.Path]::GetFileName($p))
    $items += '{"name":"' + $nameJs + '","b64":"' + $b64 + '"}'
}
$inject = '<script>window.__AUTO_XLSX_LIST = [' + ($items -join ',') + '];</script>'
$html = $html.Replace('<body>', '<body>' + "`n" + $inject)

# ---- 优先写到可视化目录（相对 vendor 路径直接可用），失败则写临时目录 --------
# 每次生成唯一文件，避免多次打开不同 xlsx 时互相覆盖；清理一小时前的旧页面。
try {
    Get-ChildItem -LiteralPath $dir -Filter '_auto_view_*.html' -File -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt (Get-Date).AddHours(-1) } |
        Remove-Item -Force -ErrorAction SilentlyContinue
} catch { }
$shortGuid = [Guid]::NewGuid().ToString('N').Substring(0, 8)
$autoFile = Join-Path $dir ('_auto_view_' + $shortGuid + '.html')
$written = $false
try {
    [System.IO.File]::WriteAllText($autoFile, $html, $utf8NoBom)
    $written = $true
} catch { $written = $false }

if (-not $written) {
    foreach ($v in @('xlsx.full.min.js', 'echarts.min.js')) {
        $vp = Join-Path $dir ('vendor\' + $v)
        if (Test-Path -LiteralPath $vp) {
            $uri = (New-Object System.Uri -ArgumentList $vp).AbsoluteUri
            $html = $html.Replace('src="vendor/' + $v + '"', 'src="' + $uri + '"')
        }
    }
    try {
        Get-ChildItem -LiteralPath ([System.IO.Path]::GetTempPath()) -Filter 'shift_view_*.html' -ErrorAction SilentlyContinue |
            Where-Object { $_.LastWriteTime -lt (Get-Date).AddHours(-1) } |
            Remove-Item -Force -ErrorAction SilentlyContinue
    } catch { }
    $autoFile = Join-Path ([System.IO.Path]::GetTempPath()) ('shift_view_' + [Guid]::NewGuid().ToString('N').Substring(0, 8) + '.html')
    [System.IO.File]::WriteAllText($autoFile, $html, $utf8NoBom)
}

$names = @($paths | ForEach-Object { [System.IO.Path]::GetFileName($_) })
Write-Host ('打开可视化: ' + ($names -join '、')) -ForegroundColor Green
Start-Html $autoFile
exit 0
