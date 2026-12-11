# AeroOps (OpenXTerm) — 开源免登录无人机算力调度、SSH 终端与飞行监控平台

**AeroOps（OpenXTerm）** 是一款基于 `server-monitor-main` 深度升级的开源工具，将 **多机 GPU / Jetson NX / 昇腾 NPU 算力实时监控**、**Xterminal 风格多标签 SSH 终端 + SFTP 文件管理** 与 **无人机多终端 `tmux` 一键起飞及 ROS 1 可视化桥接** 融为一体。

> 🔓 **完全免登录 · 纯本地运行 · 零云端依赖 · MIT 开源 · 人人可用**
> 所有服务器配置、飞行编排、快捷命令均仅保存在本机 `~/.openxterm/` 目录，绝不上传任何第三方服务器。

---

## 核心功能一览

### 1. 📊 算力与服务器实时监控（继承并增强 `server-monitor-main`）
- **免在远程装插件（Agentless）**：通过 SSH 实时采集，支持 **Linux 服务器、Windows OpenSSH、NVIDIA 多卡 GPU、华为昇腾 NPU、Jetson 开发板**。
- **集群总览 & 单机大屏**：一眼看清哪台机器有空闲显卡、显存占用、温度功耗、CPU/内存/磁盘/网络曲线、Docker 容器、tmux 会话以及「谁在做什么」任务进度。
- **支持 SSH 密钥免密 + 密码登录 + 自定义端口 + `~/.ssh/config` 自动导入**。
- **一键隐藏 IP**（录屏防泄露）与 **只读 / 安全管理模式**（带二次确认和本地审计日志）。

### 2. 💻 Xterminal 风格多标签交互式终端
- **内置离线 `xterm.js`**：无需联网加载 CDN，支持 256 色、自动窗口自适应（`FitAddon`）、可点击链接、字号调节、一键清屏与重连。
- **多标签并发**：同时打开多台远程 SSH 服务器终端 + **本机终端（Windows PowerShell / macOS & Linux Shell）**。
- **免密与密码双模式**：优先自动使用 `~/.ssh/config` 与本机密钥；如果目标主机未配免密，终端内会直接弹出一次性密码验证框。
- **终端右侧实时监控侧栏**：在敲命令的同时，旁边直接显示当前服务器的 CPU、内存、磁盘、网络吞吐与 GPU/NPU 实时状态！

### 3. 📁 可视化 SFTP 文件管理器 + 在线编辑器
- 浏览远程目录、面包屑路径跳转、返回上级/主目录、文件名即时过滤。
- **拖放上传（Drag & Drop）** 与文件选择器批量上传、一键下载、新建文件夹、重命名、递归删除。
- **内置文本/代码编辑器**：点击远程配置文件或代码文件直接在线编辑，按 `Ctrl+S` 立即写回远程服务器。

### 4. 🛰 无人机多终端 `tmux` 一键起飞 & ROS 1 可视化桥接
- **防断线多终端编排**：支持自定义窗口与分步延迟启动（如 `MAVROS`、`RealSense D455`、定位、端到端避障策略），一键并行拉起在远程 `tmux` 会话中，Wi-Fi 瞬断不掉机载进程；支持一键发送 `SIGINT` 优雅停机、实时窗口日志预览与一键 `tmux attach` 终端接管。
- **低延迟可视化回传（替代机载 RViz）**：一键探测与启停远程 `foxglove_bridge (:8765)`（配合地面站开源 **Lichtblick** 渲染 3D 点云/轨迹/姿态）与 `web_video_server (:8080)`（网页内低带宽压缩预览机载深度/相机画面），并实时浏览活跃 ROS 1 话题。

### 5. ⚡ 快捷命令库（Snippets）
- 预置 GPU/算力（`nvidia-smi`、`npu-smi`）、Docker、系统运维、tmux 等常用命令。
- 支持自定义新增/删除并持久化在 `~/.openxterm/snippets.json`，点击即刻发送到当前活跃终端执行。

---

## 快速启动（Windows / macOS / Linux）

### 环境要求
- Python 3.8+
- 依赖：`paramiko`（用于跨平台 SSH PTY 与 SFTP），Windows 额外可选 `pywinpty`（用于本机终端）

### 一键运行
- **Windows**：双击 [`start.bat`](start.bat)（首次运行会自动安装缺失的 `paramiko` / `pywinpty`），或在终端执行：
  ```powershell
  pip install -r requirements.txt
  python openxterm.py
  ```
- **macOS**：双击 [`start.command`](start.command)，或运行 `python3 openxterm.py`
- **Linux**：
  ```bash
  chmod +x start.sh
  ./start.sh
  ```

启动后自动打开浏览器访问 `http://127.0.0.1:18765`。

> 💡 如果你之前使用过 `server-monitor-main`，OpenXTerm 首次启动会自动将 `~/.server-monitor/config.json` 迁移到 `~/.openxterm/config.json`，原有服务器配置无缝保留！

### 启动参数
```bash
python openxterm.py --port 18765       # 自定义端口（被占用会自动顺延）
python openxterm.py --no-browser       # 仅启动本地服务，不自动弹浏览器
```

---

## 项目结构

| 文件 | 说明 |
| --- | --- |
| `openxterm.py` | 主后端服务（HTTP API、WebSocket 终端升级、多机监控调度、SFTP 路由） |
| `flight_manager.py` | 无人机多终端 `tmux` 编排、日志抓取与 ROS 1 可视化桥接管理 |
| `ws_server.py` | 零依赖纯 Python RFC 6455 WebSocket 服务端实现 |
| `ssh_manager.py` | 跨平台 SSH PTY、本机 PTY（pywinpty/pty）与 SFTP 连接池管理 |
| `remote_agent.py` / `remote_agent_win.ps1` | 远程无插件只读监控采集脚本（Linux / Windows） |
| `ui/index.html` | 监控大屏 + 引导向导 + 主框架 |
| `ui/workspace.js` / `ui/workspace.css` | Xterminal 风格终端、SFTP、编辑器、快捷命令与侧边监控控制器 |
| `ui/vendor/` | 离线版 `xterm.js` 及插件资源 |

---

## 开源协议

基于 [MIT License](LICENSE) 开源，欢迎自由使用、修改与二次分发。
