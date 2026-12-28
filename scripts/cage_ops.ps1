param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("edit-node", "start", "healthcheck", "shutdown", "install-distro", "login-callback")]
    [string]$Action,
    [string]$CallbackUrl = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$DistroName = "claude-cage"
$BaseDir = Split-Path -Parent $PSScriptRoot
$ConfigDir = Join-Path $BaseDir "config"
$NodeFile = Join-Path $ConfigDir "node.json"
$WorkspaceDir = Join-Path $BaseDir "workspace"
$DistroDir = Join-Path $BaseDir "distro"
$RenderPy = Join-Path $PSScriptRoot "render_singbox.py"
$SetupSh = Join-Path $PSScriptRoot "setup_inside_wsl.sh"

function Test-DistroExists {
    $list = & wsl.exe -l -q 2>$null
    if ($LASTEXITCODE -ne 0) { return $false }
    $clean = $list | ForEach-Object { ($_ -replace "`0", "").Trim() } | Where-Object { $_ -ne "" }
    return ($clean -contains $DistroName)
}

function Invoke-WslStdin {
    param(
        [string]$LinuxCommand,
        [string]$Utf8Content,
        [string]$User = "root"
    )
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $b64 = [Convert]::ToBase64String($utf8NoBom.GetBytes($Utf8Content))

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = "wsl.exe"
    $psi.Arguments = "-d $DistroName -u $User -- bash -lc `"printf '%s' '$b64' | base64 -d | { $LinuxCommand; }`""
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8

    $proc = [System.Diagnostics.Process]::Start($psi)
    $stdout = $proc.StandardOutput.ReadToEnd()
    $stderr = $proc.StandardError.ReadToEnd()
    $proc.WaitForExit()
    if ($stdout) { Write-Host $stdout.TrimEnd() }
    if ($proc.ExitCode -ne 0) {
        if ($stderr) { Write-Host $stderr.TrimEnd() -ForegroundColor Red }
        throw "WSL 命令执行失败 (ExitCode=$($proc.ExitCode)): $LinuxCommand"
    }
}

function Mount-WorkspaceOnly {
    if (-not (Test-Path $WorkspaceDir)) {
        New-Item -ItemType Directory -Path $WorkspaceDir -Force | Out-Null
    }
    Invoke-WslStdin -LinuxCommand "/usr/local/sbin/cage-mount-workspace" -Utf8Content $WorkspaceDir -User "root"
}

function Sync-NodeAndStartProxy {
    if (-not (Test-Path $NodeFile)) {
        throw "找不到节点配置文件：$NodeFile"
    }
    $nodeRaw = Get-Content -LiteralPath $NodeFile -Raw -Encoding UTF8
    $renderRaw = (Get-Content -LiteralPath $RenderPy -Raw -Encoding UTF8) -replace "`r`n", "`n"

    Invoke-WslStdin -LinuxCommand "mkdir -p /etc/claude-cage && cat > /etc/claude-cage/node.json && chmod 600 /etc/claude-cage/node.json" -Utf8Content $nodeRaw -User "root"
    Invoke-WslStdin -LinuxCommand "cat > /usr/local/sbin/render_singbox.py && chmod 755 /usr/local/sbin/render_singbox.py" -Utf8Content $renderRaw -User "root"

    Write-Host "==> 正在校验并生成 sing-box 防泄露隧道配置..." -ForegroundColor Cyan
    & wsl.exe -d $DistroName -u root -- python3 /usr/local/sbin/render_singbox.py
    if ($LASTEXITCODE -ne 0) {
        throw "节点配置尚未填写完整或校验未通过，请先双击 1_填写节点配置.bat 填写后重试。"
    }

    Write-Host "==> 正在启动断网保护（Kill Switch）与独享加密隧道..." -ForegroundColor Cyan
    & wsl.exe -d $DistroName -u root -- bash -lc "systemctl start claude-cage-killswitch.service && systemctl restart claude-cage-proxy.service"
    if ($LASTEXITCODE -ne 0) {
        & wsl.exe -d $DistroName -u root -- journalctl -u claude-cage-proxy.service -n 20 --no-pager
        throw "sing-box 隧道启动失败，请检查节点参数是否正确。"
    }
    Start-Sleep -Seconds 2
}

switch ($Action) {
    "edit-node" {
        if (-not (Test-Path $NodeFile)) {
            throw "找不到 $NodeFile"
        }
        Start-Process notepad.exe -ArgumentList "`"$NodeFile`""
    }

    "start" {
        if (-not (Test-DistroExists)) {
            Write-Host "[错误] 隔离笼子 '$DistroName' 尚未初始化完成。" -ForegroundColor Red
            exit 1
        }
        Mount-WorkspaceOnly
        Sync-NodeAndStartProxy

        Write-Host "==> 正在核验出口 IP（确保为独享节点且未泄露）..." -ForegroundColor Cyan
        & wsl.exe -d $DistroName -u claude -- bash -lc "curl -4 -fsSL --max-time 5 https://ipinfo.io/json || curl -4 -fsSL --max-time 4 https://1.1.1.1/cdn-cgi/trace"
        if ($LASTEXITCODE -ne 0) {
            Write-Host ""
            Write-Host "[拦截] 隧道未能连通外网（断网保护已生效，绝未暴露真机 IP）。请检查节点配置或网络后重试！" -ForegroundColor Yellow
            exit 1
        }

        Write-Host ""
        Write-Host "==> 校验通过！正在同步输入法偏好并弹出官方 Claude Desktop 窗口..." -ForegroundColor Green
        $pyCmd = Get-Command python.exe -ErrorAction SilentlyContinue
        $pyExe = if ($pyCmd) { $pyCmd.Source } else { "python.exe" }
        & $pyExe -c "import sys; sys.path.insert(0, r'$PSScriptRoot'); import control_center as cc; ime, tr = cc.load_prefs(); cc.sync_all_prefs_to_wsl(ime, tr); print('READER_AUTO=' + ('1' if tr.get('reader_autostart', True) else '0'))" | Tee-Object -Variable prefOut | Out-Null
        Start-Process wsl.exe -ArgumentList "-d $DistroName -u claude -- /usr/local/bin/launch-claude-desktop" -WindowStyle Hidden
        $readerPy = Join-Path $PSScriptRoot "claude_reader_win.py"
        if ((Test-Path $readerPy) -and (($prefOut -join "`n") -notmatch "READER_AUTO=0")) {
            $pywCmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
            $pyw = if ($pywCmd) { $pywCmd.Source } else { "pythonw.exe" }
            Start-Process $pyw -ArgumentList "`"$readerPy`"" -WindowStyle Hidden
        }
        Write-Host "已发出启动指令，请稍候几秒等待 Claude Desktop 窗口弹出。" -ForegroundColor Green
    }

    "healthcheck" {
        if (-not (Test-DistroExists)) {
            Write-Host "[错误] 隔离笼子 '$DistroName' 尚未初始化完成。" -ForegroundColor Red
            exit 1
        }
        Mount-WorkspaceOnly
        Sync-NodeAndStartProxy
        & wsl.exe -d $DistroName -u claude -- /usr/local/bin/cage-healthcheck

        Write-Host ""
        Write-Host "6. 断网保护（Kill Switch）自动实测：" -ForegroundColor Cyan
        Write-Host "   正在临时停掉代理隧道，测试笼内是否立即彻底断网..."
        & wsl.exe -d $DistroName -u root -- systemctl stop claude-cage-proxy.service
        Start-Sleep -Seconds 1
        & wsl.exe -d $DistroName -u claude -- bash -lc "curl -4 -sS --max-time 4 https://api.ipify.org >/dev/null 2>&1"
        if ($LASTEXITCODE -ne 0) {
            Write-Host "   - [通过] 代理停止后，笼内直连外网已被硬拦截，零泄露！" -ForegroundColor Green
        } else {
            Write-Host "   - [警告] 代理停止后仍能访问外网，请立即停止使用并排查防火墙！" -ForegroundColor Red
        }
        Write-Host "   正在恢复代理隧道..."
        & wsl.exe -d $DistroName -u root -- systemctl start claude-cage-proxy.service
        Start-Sleep -Seconds 2
        $ipBack = & wsl.exe -d $DistroName -u claude -- bash -lc "curl -4 -sS --max-time 8 https://api.ipify.org 2>/dev/null"
        if ($ipBack) {
            Write-Host "   - [已恢复] 当前出口 IPv4: $ipBack" -ForegroundColor Green
        } else {
            Write-Host "   - [提示] 隧道恢复较慢，请稍后重试。" -ForegroundColor Yellow
        }
    }

    "shutdown" {
        Write-Host "==> 正在彻底关闭 WSL 隔离笼子并释放全部内存..." -ForegroundColor Cyan
        & wsl.exe --shutdown
        Write-Host "[完成] 隔离笼子已完全关闭，占用的内存已归还 Windows。" -ForegroundColor Green
    }

    "login-callback" {
        if (-not $CallbackUrl) {
            $CallbackUrl = Read-Host "请粘贴从指纹浏览器复制出来的 claude:// 回调链接"
        }
        if ($CallbackUrl) {
            Mount-WorkspaceOnly
            & wsl.exe -d $DistroName -u claude -- /usr/local/bin/launch-claude-desktop "$CallbackUrl"
        }
    }

    "install-distro" {
        $rootfs = Join-Path $BaseDir "downloads\ubuntu-24.04-wsl-amd64.rootfs.tar.gz"
        if (-not (Test-Path $rootfs)) {
            throw "找不到离线 Ubuntu 镜像：$rootfs"
        }
        if (-not (Test-Path $DistroDir)) {
            New-Item -ItemType Directory -Path $DistroDir -Force | Out-Null
        }
        if (-not (Test-DistroExists)) {
            Write-Host "==> 正在将 Ubuntu 24.04 导入为独立笼子 '$DistroName'（存放于 $DistroDir，不占 C 盘）..." -ForegroundColor Cyan
            & wsl.exe --import $DistroName $DistroDir $rootfs --version 2
            if ($LASTEXITCODE -ne 0) { throw "wsl --import 失败！" }
        } else {
            Write-Host "==> 笼子 '$DistroName' 已存在，跳过导入。" -ForegroundColor Yellow
        }

        $setupRaw = (Get-Content -LiteralPath $SetupSh -Raw -Encoding UTF8) -replace "`r`n", "`n"
        Invoke-WslStdin -LinuxCommand "cat > /root/setup_inside_wsl.sh && chmod +x /root/setup_inside_wsl.sh" -Utf8Content $setupRaw -User "root"

        Write-Host "==> 正在笼子内部安装依赖、sing-box 与官方 Claude Desktop（首次装机耗时约 2~5 分钟）..." -ForegroundColor Cyan
        & wsl.exe -d $DistroName -u root -- bash /root/setup_inside_wsl.sh
        if ($LASTEXITCODE -ne 0) { throw "笼内初始化脚本执行失败！" }

        Write-Host "==> 正在重启笼子并部署暖风输入法 C++ 插件与无头伴读守护服务..." -ForegroundColor Cyan
        & wsl.exe --shutdown
        Start-Sleep -Seconds 2
        $pyCmd = Get-Command python.exe -ErrorAction SilentlyContinue
        $pyExe = if ($pyCmd) { $pyCmd.Source } else { "python.exe" }
        $syncPy = Join-Path $PSScriptRoot "sync_cage_services.py"
        if (Test-Path $syncPy) {
            & $pyExe "$syncPy"
        }
        Write-Host "[完成] 隔离笼子搭建完毕！请先填写 config/node.json，再运行防泄露体检验证。" -ForegroundColor Green
    }
}
