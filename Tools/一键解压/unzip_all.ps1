# ============================================================================
#  一键解压：把当前文件夹内所有压缩包解压到当前文件夹下的 output 子文件夹
#  支持 .rar / .zip / .7z / .tar / .gz / .tgz / .bz2 / .xz
#  优先使用 7-Zip（7z.exe），其次 WinRAR/UnRAR，最后 .zip 用系统 Expand-Archive
# ============================================================================
param(
    [string]$Dir = '',
    [string]$OutDir = 'output'
)

$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
if ([string]::IsNullOrWhiteSpace($Dir)) { $Dir = (Get-Location).Path }
if (-not (Test-Path -LiteralPath $Dir)) {
    Write-Host ('目录不存在: ' + $Dir) -ForegroundColor Red
    exit 1
}
$Dir = (Resolve-Path -LiteralPath $Dir).Path
if ([string]::IsNullOrWhiteSpace($OutDir)) { $OutDir = 'output' }
$dest = [System.IO.Path]::GetFullPath((Join-Path $Dir $OutDir))

Write-Host '============================================================'
Write-Host (' 目标目录: ' + $Dir)
Write-Host (' 解压到  : ' + $dest)
Write-Host '============================================================'

$exts = @('.rar', '.zip', '.7z', '.tar', '.gz', '.tgz', '.bz2', '.xz')
$archives = @(Get-ChildItem -LiteralPath $Dir -File -ErrorAction SilentlyContinue |
    Where-Object {
        $exts -contains $_.Extension.ToLowerInvariant() -and
        $_.Name -notmatch '\.part(0?[2-9]|[1-9][0-9]+)\.rar$'
    } | Sort-Object Name)
if ($archives.Count -eq 0) {
    Write-Host '没有找到压缩包文件（.rar/.zip/.7z/.tar/.gz 等）。' -ForegroundColor Yellow
    exit 0
}
Write-Host ('找到压缩包: ' + $archives.Count + ' 个')
Write-Host ''

try {
    if (-not (Test-Path -LiteralPath $dest)) { New-Item -ItemType Directory -Path $dest -Force | Out-Null }
} catch {
    Write-Host ('创建输出文件夹失败: ' + $dest + '  ' + $_.Exception.Message) -ForegroundColor Red
    exit 1
}

# 解压前把 output 中已存在的文件备份到带时间戳的同级目录，保留相对路径；
# output 为空则不创建备份。不提示、不阻塞，解压目标仍为 output。
function Backup-ExistingOutput {
    if (-not (Test-Path -LiteralPath $dest)) { return }
    $existing = @(Get-ChildItem -LiteralPath $dest -File -Recurse -ErrorAction SilentlyContinue)
    if ($existing.Count -eq 0) { return }

    $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
    $backupName = $OutDir + '_backup_' + $stamp
    $backupDest = Join-Path $Dir $backupName
    $suffix = 1
    while (Test-Path -LiteralPath $backupDest) {
        $backupDest = Join-Path $Dir ($backupName + '_' + $suffix)
        $suffix++
    }
    try {
        New-Item -ItemType Directory -Path $backupDest -Force | Out-Null
    } catch {
        Write-Host ('创建备份目录失败，跳过备份: ' + $_.Exception.Message) -ForegroundColor Yellow
        return
    }
    $copied = 0
    foreach ($f in $existing) {
        $rel = $f.FullName.Substring($dest.Length)
        if ($rel.StartsWith('\') -or $rel.StartsWith('/')) { $rel = $rel.Substring(1) }
        $target = Join-Path $backupDest $rel
        try {
            $parent = [System.IO.Path]::GetDirectoryName($target)
            if (-not (Test-Path -LiteralPath $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
            Copy-Item -LiteralPath $f.FullName -Destination $target -Force
            $copied++
        } catch {
            Write-Host ('备份文件失败: ' + $f.FullName + '  ' + $_.Exception.Message) -ForegroundColor Yellow
        }
    }
    Write-Host ('已备份 output 中原有 ' + $copied + ' 个文件 -> ' + [System.IO.Path]::GetFileName($backupDest)) -ForegroundColor Cyan
}
Backup-ExistingOutput

function Find-Tool {
    param([string[]]$Names, [string[]]$Paths)
    foreach ($n in $Names) {
        $c = Get-Command $n -ErrorAction SilentlyContinue
        if ($null -ne $c) { return $c.Source }
    }
    foreach ($p in $Paths) {
        if (-not [string]::IsNullOrWhiteSpace($p) -and (Test-Path -LiteralPath $p)) { return $p }
    }
    return $null
}

$pf = $env:ProgramFiles
$pf86 = ${env:ProgramFiles(x86)}
$sevenZip = Find-Tool -Names @('7z.exe', '7za.exe', '7zz.exe') -Paths @(
    $(if ($pf) { Join-Path $pf '7-Zip\7z.exe' }),
    $(if ($pf86) { Join-Path $pf86 '7-Zip\7z.exe' })
)
$unrar = Find-Tool -Names @('UnRAR.exe', 'unrar.exe') -Paths @(
    $(if ($pf) { Join-Path $pf 'WinRAR\UnRAR.exe' }),
    $(if ($pf86) { Join-Path $pf86 'WinRAR\UnRAR.exe' })
)
$winrar = Find-Tool -Names @('WinRAR.exe') -Paths @(
    $(if ($pf) { Join-Path $pf 'WinRAR\WinRAR.exe' }),
    $(if ($pf86) { Join-Path $pf86 'WinRAR\WinRAR.exe' })
)
if (-not $sevenZip -and -not $unrar -and -not $winrar) {
    Write-Host '未找到 7-Zip / WinRAR，.rar / .7z 将无法解压；.zip 使用系统自带功能。' -ForegroundColor Yellow
    Write-Host '建议安装 7-Zip 或 WinRAR 后重试。'
    Write-Host ''
}

$ok = 0; $fail = 0; $failedNames = @()
foreach ($a in $archives) {
    Write-Host ('[' + ($ok + $fail + 1) + '/' + $archives.Count + '] ' + $a.Name) -NoNewline
    $done = $false
    $ext = $a.Extension.ToLowerInvariant()
    try {
        if ($sevenZip) {
            $out = & $sevenZip x -y ("-o" + $dest) $a.FullName 2>&1
            if ($LASTEXITCODE -eq 0) { $done = $true }
        }
        if (-not $done -and $ext -eq '.rar' -and $unrar) {
            $out = & $unrar x -y -o+ $a.FullName ($dest + [System.IO.Path]::DirectorySeparatorChar) 2>&1
            if ($LASTEXITCODE -eq 0) { $done = $true }
        }
        if (-not $done -and $ext -eq '.rar' -and $winrar) {
            $p = Start-Process -FilePath $winrar -ArgumentList @('x', '-y', '-ibck', ('"' + $a.FullName + '"'), ('"' + $dest + '\"')) -Wait -PassThru
            if ($p.ExitCode -eq 0) { $done = $true }
        }
        if (-not $done -and $ext -eq '.zip') {
            try { Expand-Archive -LiteralPath $a.FullName -DestinationPath $dest -Force -ErrorAction Stop; $done = $true } catch { }
        }
        if (-not $done -and $ext -in @('.tar', '.gz', '.tgz', '.bz2', '.xz')) {
            $tar = Get-Command tar.exe -ErrorAction SilentlyContinue
            if ($tar) {
                & $tar.Source -xf $a.FullName -C $dest 2>&1 | Out-Null
                if ($LASTEXITCODE -eq 0) { $done = $true }
            }
        }
    } catch {
        $done = $false
    }
    if ($done) {
        $ok++
        Write-Host '  OK' -ForegroundColor Green
    } else {
        $fail++
        $failedNames += $a.Name
        Write-Host '  FAILED' -ForegroundColor Red
    }
}

Write-Host ''
Write-Host '============================================================'
Write-Host (' 完成: 成功 ' + $ok + ' 个, 失败 ' + $fail + ' 个')
Write-Host (' 输出目录: ' + $dest)
if ($fail -gt 0) {
    Write-Host ' 失败列表:' -ForegroundColor Yellow
    foreach ($n in $failedNames) { Write-Host ('   ' + $n) }
}
Write-Host '============================================================'
if ($fail -gt 0) { exit 2 } else { exit 0 }
