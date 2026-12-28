$ErrorActionPreference = "Stop"
$BaseDir = Split-Path -Parent $PSScriptRoot
$DownloadsDir = Join-Path $BaseDir "downloads"
New-Item -ItemType Directory -Path $DownloadsDir -Force | Out-Null
$logFile = Join-Path $DownloadsDir "enable_wsl.log"
Start-Transcript -Path $logFile -Force | Out-Null

try {
    Write-Host "==> [1/3] 启用 Microsoft-Windows-Subsystem-Linux..." -ForegroundColor Cyan
    & dism.exe /online /enable-feature /featurename:Microsoft-Windows-Subsystem-Linux /all /norestart
    $dism1 = $LASTEXITCODE
    Write-Host "DISM WSL exit code: $dism1 (0=成功, 3010=成功但需重启)"

    Write-Host "==> [2/3] 启用 VirtualMachinePlatform..." -ForegroundColor Cyan
    & dism.exe /online /enable-feature /featurename:VirtualMachinePlatform /all /norestart
    $dism2 = $LASTEXITCODE
    Write-Host "DISM VMP exit code: $dism2 (0=成功, 3010=成功但需重启)"

    $msiPath = Join-Path $DownloadsDir "wsl-latest.x64.msi"
    if (Test-Path -LiteralPath $msiPath) {
        Write-Host "==> [3/3] 安装微软官方 WSL 2 MSI..." -ForegroundColor Cyan
        $msiLog = Join-Path $DownloadsDir "wsl_msi.log"
        $p = Start-Process -FilePath "msiexec.exe" -ArgumentList @("/i", "`"$msiPath`"", "/qn", "/norestart", "/L*v", "`"$msiLog`"") -Wait -PassThru
        Write-Host "MSI exit code: $($p.ExitCode) (0=成功, 3010=成功但需重启)"
    } else {
        Write-Host "[警告] 未找到 $msiPath" -ForegroundColor Yellow
    }

    if ($dism1 -eq 3010 -or $dism2 -eq 3010) {
        Write-Host "REBOOT_REQUIRED=TRUE" -ForegroundColor Yellow
    } else {
        Write-Host "REBOOT_REQUIRED=FALSE" -ForegroundColor Green
    }
} finally {
    Stop-Transcript | Out-Null
}
