# 一键部署（Windows）：装依赖 → 自检 → 预下载模型
# 用法：powershell -ExecutionPolicy Bypass -File install.ps1
#      powershell -ExecutionPolicy Bypass -File install.ps1 -Python "C:\Python312\python.exe"
param(
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$kb = Join-Path $root "scripts\douyin_kb.py"

Write-Host "== [1/2] 安装 Python 依赖 ==" -ForegroundColor Cyan
& $Python -m pip install --upgrade pip
& $Python -m pip install -r (Join-Path $root "scripts\requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "依赖安装失败" }

Write-Host "== [2/2] 自检 + 预下载模型 ==" -ForegroundColor Cyan
& $Python $kb doctor --prefetch
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "自检没全过：看上面标 ✗ 的项补齐再跑一次。" -ForegroundColor Yellow
    Write-Host "  - 缺 ffmpeg：把 ffmpeg.exe 放进 PATH，或设 DOUYIN_KB_FFMPEG"
    Write-Host "  - 缺登录态：先在有抖音登录的 CloakBrowser(9333) 上跑 cookie --refresh"
    exit 1
}

Write-Host ""
Write-Host "装好了。下一步：" -ForegroundColor Green
Write-Host "  $Python $kb build --url <抖音主页或视频链接> --out <知识库目录>"
