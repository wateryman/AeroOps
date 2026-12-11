#!/usr/bin/env bash
cd "$(dirname "$0")"
if ! python3 -c "import paramiko" >/dev/null 2>&1; then
  echo "[INFO] 首次运行：正在安装 SSH/SFTP 依赖 (paramiko)..."
  python3 -m pip install -r requirements.txt
fi
python3 openxterm.py "$@"
