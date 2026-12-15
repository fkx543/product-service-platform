<#
.SYNOPSIS
    启动设备端产品服务与 Web 控制台。
.EXAMPLE
    .\scripts\start.ps1
    .\scripts\start.ps1 -Port 18080 -HostAddress 0.0.0.0 -NoBrowser
#>
param(
    # 监听端口：与 avahi/nftables 中发布的 18080 保持一致。
    [int]$Port = 18080,
    # 默认监听所有网卡，便于局域网观看端访问；仅本机调试可改为 127.0.0.1。
    [string]$HostAddress = "0.0.0.0",
    # 无桌面/自动化场景下不自动拉起浏览器。
    [switch]$NoBrowser
)

# 任一命令失败即终止，避免依赖安装失败后仍继续启动。
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
# 统一工作目录，保证相对路径的 config/、web/、storage/ 解析正确。
Set-Location $root

# 优先使用项目虚拟环境，其次回退到系统 python。
$python = if (Test-Path ".venv\Scripts\python.exe") { ".venv\Scripts\python.exe" } else { "python" }

# 探测核心依赖；不存在时再安装，避免每次启动都跑 pip。
& $python -c "import aiohttp, pydantic" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "缺少运行依赖，正在安装 requirements.txt ..." -ForegroundColor Yellow
    & $python -m pip install -r requirements.txt
}

$cliArgs = @("-m", "product_service", "--port", "$Port", "--host", $HostAddress)
if ($NoBrowser) { $cliArgs += "--no-browser" }

Write-Host "启动: $python $($cliArgs -join ' ')" -ForegroundColor Cyan
# 前台运行并透传退出码，便于任务计划程序/脚本判断服务是否异常退出。
& $python @cliArgs
