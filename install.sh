#!/usr/bin/env bash
# 一键部署（macOS / Linux）：装依赖 → 自检 → 预下载模型
# 用法：bash install.sh [python3.12]
set -euo pipefail

PY="${1:-python3}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
KB="$ROOT/scripts/douyin_kb.py"

echo "== [1/2] 安装 Python 依赖 =="
"$PY" -m pip install --upgrade pip
"$PY" -m pip install -r "$ROOT/scripts/requirements.txt"

echo "== [2/2] 自检 + 预下载模型 =="
"$PY" "$KB" doctor --prefetch || {
  echo
  echo "自检没全过：看上面标 ✗ 的项补齐再跑一次。"
  echo "  - 缺 ffmpeg：apt/brew 装 ffmpeg，或设 DOUYIN_KB_FFMPEG"
  echo "  - 缺登录态：先在有抖音登录的 CloakBrowser(9333) 上跑 cookie --refresh"
  exit 1
}

echo
echo "装好了。下一步："
echo "  $PY $KB build --url <抖音主页或视频链接> --out <知识库目录>"
