#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[ERROR] 未检测到 python3，请先安装 Python 3.8+"
  exit 1
fi

if ! python3 -c "import paramiko" >/dev/null 2>&1; then
  echo "[INFO] 首次运行：正在安装 SSH/SFTP 依赖 (paramiko)..."
  python3 -m pip install -r requirements.txt
fi

exec python3 openxterm.py "$@"
