$ErrorActionPreference = "Stop"

$RepoRoot           = Split-Path -Parent $PSScriptRoot
$ConfigPath         = Join-Path $RepoRoot "config\bridge.config.ps1"
$ExampleConfigPath  = Join-Path $RepoRoot "config\bridge.config.example.ps1"

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    Write-Host "[错误] 未找到个人配置文件：$ConfigPath" -ForegroundColor Red
    Write-Host "       请先复制模板文件并填写您的个人配置：" -ForegroundColor Yellow
    Write-Host "       Copy-Item `"$ExampleConfigPath`" `"$ConfigPath`"" -ForegroundColor Yellow
    Read-Host "按回车键退出"
    exit 1
}

# 默认参数（可在 config/bridge.config.ps1 中覆盖）
$PythonExe              = "python"
$BridgeScript           = Join-Path $RepoRoot "agy_bridge_mcp.py"
$SecretPath             = ""
$ProxyUrl               = ""
$TunnelName             = "agy-mcp"
$Port                   = 8765
$PublicUrl              = ""
$WorkspaceRoot          = Join-Path $env:USERPROFILE "agy-workspace"
$ProjectsConfig         = Join-Path $RepoRoot "config\projects.json"
$DefaultSkipPermissions = $true
$LogDir                 = Join-Path $RepoRoot "logs"

. $ConfigPath

if ([string]::IsNullOrWhiteSpace($SecretPath) -or $SecretPath -like "REPLACE_WITH_*") {
    Write-Host "[错误] 请先在 $ConfigPath 中设置高熵随机密钥 `$SecretPath。" -ForegroundColor Red
    Read-Host "按回车键退出"
    exit 1
}

if ([string]::IsNullOrWhiteSpace($PublicUrl) -or $PublicUrl -like "*REPLACE_WITH_*") {
    Write-Host "[错误] 请先在 $ConfigPath 中设置您的 Dev Tunnel 公网地址 `$PublicUrl。" -ForegroundColor Red
    Read-Host "按回车键退出"
    exit 1
}

if (-not (Test-Path -LiteralPath $BridgeScript)) {
    Write-Host "[错误] 未找到 Bridge 主程序：$BridgeScript" -ForegroundColor Red
    Read-Host "按回车键退出"
    exit 1
}

# 禁用 Windows 控制台快速编辑模式（防止鼠标误点控制台导致后台输出阻塞与进程假死）
$DisableQuickEdit = 'try { Add-Type -MemberDefinition ''[DllImport("kernel32.dll")] public static extern IntPtr GetStdHandle(int n); [DllImport("kernel32.dll")] public static extern bool GetConsoleMode(IntPtr h, out uint m); [DllImport("kernel32.dll")] public static extern bool SetConsoleMode(IntPtr h, uint m);'' -Name Win32Console -Namespace AgyBridge -ErrorAction SilentlyContinue | Out-Null; $h = [AgyBridge.Win32Console]::GetStdHandle(-10); [uint32]$m = 0; if ([AgyBridge.Win32Console]::GetConsoleMode($h, [ref]$m)) { [AgyBridge.Win32Console]::SetConsoleMode($h, ($m -band ([uint32]0xFFFFFFBF)) -bor ([uint32]0x0080)) | Out-Null } } catch {}'
Invoke-Expression $DisableQuickEdit

$Host.UI.RawUI.WindowTitle = "AGY Bridge Console (Press Q to Stop All)"

function Stop-StaleServices {
    Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique |
        ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
    Get-Process -Name "devtunnel" -ErrorAction SilentlyContinue |
        Stop-Process -Force -ErrorAction SilentlyContinue
}

function Test-LocalPortReady([int]$CheckPort) {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $iar = $client.BeginConnect("127.0.0.1", $CheckPort, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne(500, $false)
        if ($ok) { $client.EndConnect($iar) }
        $client.Close()
        return $ok
    } catch {
        return $false
    }
}

function Initialize-LogDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string[]]$FileNames
    )
    if (-not (Test-Path -LiteralPath $Path)) {
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
    }
    $paths = @{}
    foreach ($name in $FileNames) {
        $fullPath = Join-Path $Path $name
        [System.IO.File]::WriteAllBytes($fullPath, [byte[]]@())
        $paths[$name] = $fullPath
    }
    return $paths
}

function New-LogTailState {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Prefix,
        [Parameter(Mandatory = $true)][ConsoleColor]$PrefixColor
    )
    return [pscustomobject]@{
        Path        = $Path
        Prefix      = $Prefix
        PrefixColor = $PrefixColor
        Offset      = [long]0
        Decoder     = [System.Text.Encoding]::UTF8.GetDecoder()
        PartialLine = ""
    }
}

function Read-LogIncremental {
    param(
        [Parameter(Mandatory = $true)]$State,
        [switch]$Flush
    )
    if (-not (Test-Path -LiteralPath $State.Path)) {
        return @()
    }

    $lines = New-Object System.Collections.Generic.List[string]
    $fs = $null
    try {
        $fs = New-Object System.IO.FileStream(
            $State.Path,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::ReadWrite
        )
        if ($fs.Length -lt $State.Offset) {
            $State.Offset = [long]0
            $State.Decoder = [System.Text.Encoding]::UTF8.GetDecoder()
            $State.PartialLine = ""
        }
        $remaining = $fs.Length - $State.Offset
        if ($remaining -gt 0) {
            $fs.Seek($State.Offset, [System.IO.SeekOrigin]::Begin) | Out-Null
            $bufferSize = [int][Math]::Min($remaining, 65536)
            $buffer = New-Object byte[] $bufferSize
            $sb = New-Object System.Text.StringBuilder
            while ($true) {
                $bytesRead = $fs.Read($buffer, 0, $buffer.Length)
                if ($bytesRead -le 0) { break }
                $State.Offset += $bytesRead
                $charCount = $State.Decoder.GetCharCount($buffer, 0, $bytesRead, $false)
                if ($charCount -gt 0) {
                    $chars = New-Object char[] $charCount
                    [void]$State.Decoder.GetChars($buffer, 0, $bytesRead, $chars, 0, $false)
                    [void]$sb.Append($chars)
                }
            }
            if ($sb.Length -gt 0) {
                $text = $State.PartialLine + $sb.ToString()
                $parts = $text.Split([char]"`n")
                for ($i = 0; $i -lt ($parts.Length - 1); $i++) {
                    $lines.Add($parts[$i].TrimEnd([char]"`r").TrimStart([char]0xFEFF))
                }
                $State.PartialLine = $parts[$parts.Length - 1]
            }
        }
    } finally {
        if ($null -ne $fs) {
            $fs.Dispose()
        }
    }

    if ($Flush -and $State.PartialLine.Length -gt 0) {
        $lines.Add($State.PartialLine.TrimEnd([char]"`r").TrimStart([char]0xFEFF))
        $State.PartialLine = ""
    }

    return $lines.ToArray()
}

function Write-LogLine {
    param(
        [Parameter(Mandatory = $true)][string]$Prefix,
        [Parameter(Mandatory = $true)][ConsoleColor]$PrefixColor,
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Line
    )
    Write-Host -NoNewline "$Prefix " -ForegroundColor $PrefixColor
    Write-Host $Line
}

$mcpProc = $null
$tunnelProc = $null

try {
    Write-Host "[1/4] 清理旧的 $Port 端口占用与残留 devtunnel 进程..." -ForegroundColor Cyan
    Stop-StaleServices
    Start-Sleep -Milliseconds 500

    $logPaths = Initialize-LogDirectory -Path $LogDir -FileNames @(
        "mcp.out.log",
        "mcp.err.log",
        "tunnel.out.log",
        "tunnel.err.log"
    )
    $mcpOutState    = New-LogTailState -Path $logPaths["mcp.out.log"]    -Prefix "[MCP]"    -PrefixColor Cyan
    $mcpErrState    = New-LogTailState -Path $logPaths["mcp.err.log"]    -Prefix "[MCP]"    -PrefixColor Cyan
    $tunnelOutState = New-LogTailState -Path $logPaths["tunnel.out.log"] -Prefix "[TUNNEL]" -PrefixColor DarkYellow
    $tunnelErrState = New-LogTailState -Path $logPaths["tunnel.err.log"] -Prefix "[TUNNEL]" -PrefixColor DarkYellow
    $logStates      = @($mcpOutState, $mcpErrState, $tunnelOutState, $tunnelErrState)

    Write-Host "[2/4] 后台静默启动本地 MCP 服务 (agy_bridge_mcp.py)..." -ForegroundColor Cyan
    # 隔离代理环境变量：本地 FastMCP 监听 127.0.0.1，避免受本机系统代理变量干扰；子进程 agy.exe 会单独读取 AGY_PROXY_URL
    Remove-Item Env:HTTP_PROXY -ErrorAction SilentlyContinue
    Remove-Item Env:HTTPS_PROXY -ErrorAction SilentlyContinue
    $env:MCP_SECRET_PATH              = $SecretPath
    $env:AGY_PROXY_URL                = $ProxyUrl
    $env:AGY_WORKSPACE_ROOT           = $WorkspaceRoot
    $env:AGY_PROJECTS_CONFIG          = $ProjectsConfig
    $env:AGY_BRIDGE_PORT              = "$Port"
    $env:AGY_DEFAULT_SKIP_PERMISSIONS = if ($DefaultSkipPermissions) { "true" } else { "false" }
    $env:PYTHONUNBUFFERED             = "1"
    $env:PYTHONIOENCODING             = "utf-8"

    $mcpProc = Start-Process -FilePath $PythonExe `
        -ArgumentList @('"' + $BridgeScript + '"') `
        -WindowStyle Hidden `
        -RedirectStandardOutput $logPaths["mcp.out.log"] `
        -RedirectStandardError $logPaths["mcp.err.log"] `
        -PassThru

    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        if ($mcpProc.HasExited) { break }
        if (Test-LocalPortReady $Port) { $ready = $true; break }
        Start-Sleep -Milliseconds 500
    }
    if (-not $ready) {
        Write-Host "[错误] 本地 $Port 端口启动超时或 MCP 进程提前退出，请查看日志文件：" -ForegroundColor Red
        Write-Host "       $($logPaths['mcp.out.log'])" -ForegroundColor Red
        Write-Host "       $($logPaths['mcp.err.log'])" -ForegroundColor Red
        foreach ($s in @($mcpOutState, $mcpErrState)) {
            foreach ($line in (Read-LogIncremental -State $s -Flush)) {
                if ($line -ne "") {
                    Write-LogLine -Prefix $s.Prefix -PrefixColor $s.PrefixColor -Line $line
                }
            }
        }
        Read-Host "按回车键退出"
        exit 1
    }
    Write-Host "      本地 127.0.0.1:$Port 已就绪。" -ForegroundColor Green

    $proxyLabel = if ([string]::IsNullOrWhiteSpace($ProxyUrl)) { "直连网络" } else { "代理 $ProxyUrl" }
    Write-Host "[3/4] 通过${proxyLabel}后台静默启动 Dev Tunnel ($TunnelName)..." -ForegroundColor Cyan
    $devtunnelCmd = Get-Command devtunnel -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($devtunnelCmd -and $devtunnelCmd.Source) {
        $DevTunnelExe = $devtunnelCmd.Source
    } elseif (Test-Path -LiteralPath (Join-Path $RepoRoot "devtunnel.exe")) {
        $DevTunnelExe = Join-Path $RepoRoot "devtunnel.exe"
    } elseif (Test-Path -LiteralPath (Join-Path $PSScriptRoot "devtunnel.exe")) {
        $DevTunnelExe = Join-Path $PSScriptRoot "devtunnel.exe"
    } else {
        Write-Host "[错误] 未找到 devtunnel 可执行文件（PATH 及仓库目录均不可用）。" -ForegroundColor Red
        Read-Host "按回车键退出"
        exit 1
    }

    if (-not [string]::IsNullOrWhiteSpace($ProxyUrl)) {
        $env:HTTP_PROXY  = $ProxyUrl
        $env:HTTPS_PROXY = $ProxyUrl
        $env:NO_PROXY    = "localhost,127.0.0.1"
    }

    $tunnelProc = Start-Process -FilePath $DevTunnelExe `
        -ArgumentList @("host", $TunnelName) `
        -WindowStyle Hidden `
        -RedirectStandardOutput $logPaths["tunnel.out.log"] `
        -RedirectStandardError $logPaths["tunnel.err.log"] `
        -PassThru

    Write-Host "[4/4] 等待公网链路就绪并执行连通性自检..." -ForegroundColor Cyan
    $publicOk = $false
    for ($i = 1; $i -le 12; $i++) {
        if ($tunnelProc.HasExited) { break }
        Start-Sleep -Seconds 2
        $curlArgs = @("-s", "-o", "NUL", "-w", "%{http_code}")
        if (-not [string]::IsNullOrWhiteSpace($ProxyUrl)) {
            $curlArgs += @("-x", $ProxyUrl)
        }
        $curlArgs += @(
            "--max-time", "5",
            "-X", "POST",
            "-H", "Content-Type: application/json",
            "-H", "Accept: application/json, text/event-stream",
            "-d", "{}",
            $PublicUrl
        )
        $httpCode = (& curl.exe @curlArgs)
        if ($httpCode -eq "400" -or $httpCode -eq "200") {
            $publicOk = $true
            break
        }
        Write-Host "      重试中 ($i/12，当前 HTTP 状态码: $httpCode)..." -ForegroundColor DarkGray
    }

    Write-Host ""
    Write-Host "================================================================" -ForegroundColor Green
    if ($publicOk) {
        Write-Host "  全链路自检通过！可直接回 Gemini App 使用 Connected App" -ForegroundColor Green
    } else {
        Write-Host "  [警告] 公网自检暂未返回 200/400，请观察下方 [TUNNEL] 日志或检查 $LogDir" -ForegroundColor Yellow
    }
    Write-Host "  公网 MCP 地址 : $PublicUrl"
    Write-Host "  日志目录      : $LogDir"
    Write-Host "  操作提示      : 在此窗口按 [Q] 键或 Ctrl+C 可一键关闭 MCP 和 Dev Tunnel"
    Write-Host "================================================================" -ForegroundColor Green
    Write-Host ""

    $mcpExitReported = $false
    $tunnelExitReported = $false

    while ($true) {
        foreach ($state in $logStates) {
            foreach ($line in (Read-LogIncremental -State $state)) {
                Write-LogLine -Prefix $state.Prefix -PrefixColor $state.PrefixColor -Line $line
            }
        }

        if ($mcpProc -and $mcpProc.HasExited -and -not $mcpExitReported) {
            foreach ($state in @($mcpOutState, $mcpErrState)) {
                foreach ($line in (Read-LogIncremental -State $state -Flush)) {
                    Write-LogLine -Prefix $state.Prefix -PrefixColor $state.PrefixColor -Line $line
                }
            }
            Write-Host ""
            Write-Host "[告警] MCP 后台进程已异常退出 (PID: $($mcpProc.Id), ExitCode: $($mcpProc.ExitCode))！" -ForegroundColor Red
            Write-Host "       日志路径: $($logPaths['mcp.out.log']) | $($logPaths['mcp.err.log'])" -ForegroundColor Red
            $mcpExitReported = $true
        }

        if ($tunnelProc -and $tunnelProc.HasExited -and -not $tunnelExitReported) {
            foreach ($state in @($tunnelOutState, $tunnelErrState)) {
                foreach ($line in (Read-LogIncremental -State $state -Flush)) {
                    Write-LogLine -Prefix $state.Prefix -PrefixColor $state.PrefixColor -Line $line
                }
            }
            Write-Host ""
            Write-Host "[告警] DevTunnel 后台进程已异常退出 (PID: $($tunnelProc.Id), ExitCode: $($tunnelProc.ExitCode))！" -ForegroundColor Red
            Write-Host "       日志路径: $($logPaths['tunnel.out.log']) | $($logPaths['tunnel.err.log'])" -ForegroundColor Red
            $tunnelExitReported = $true
        }

        if (-not [Console]::IsInputRedirected -and [Console]::KeyAvailable) {
            $key = [Console]::ReadKey($true)
            if ($key.Key -eq [ConsoleKey]::Q) {
                break
            }
        }

        Start-Sleep -Milliseconds 250
    }
} finally {
    Write-Host "`n正在停止 MCP 服务与 Dev Tunnel..." -ForegroundColor Yellow
    if ($mcpProc -and -not $mcpProc.HasExited) {
        & taskkill /PID $mcpProc.Id /T /F 2>$null | Out-Null
    }
    if ($tunnelProc -and -not $tunnelProc.HasExited) {
        & taskkill /PID $tunnelProc.Id /T /F 2>$null | Out-Null
    }
    Stop-StaleServices
    Write-Host "已全部停止。" -ForegroundColor Green
    Start-Sleep -Seconds 1
}
