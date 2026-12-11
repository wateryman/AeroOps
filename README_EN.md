# Server Monitor — Cross-Platform Agentless Server & GPU/NPU Dashboard

**English** | [简体中文](README.md)

**Server Monitor** is a lightweight, zero-dependency, cross-platform dashboard for monitoring multiple **Linux / Windows servers, NVIDIA GPUs, Huawei Ascend NPUs, and Jetson edge devices** over persistent SSH streams.

No remote daemon installation, no extra firewall ports, and no third-party Python packages required.

---

## Highlights

- **Cross-Platform**: Runs on **Windows 10/11, macOS, and Linux** with Python 3 standard library only.
- **Agentless over SSH**: Streams lightweight read-only collectors (`remote_agent.py` / `remote_agent_win.ps1`) over persistent SSH connections.
- **Built-in Interactive Setup Wizard**: Automatically opens on first run to guide SSH key setup, import hosts from `~/.ssh/config`, test connectivity, and auto-detect GPU/NPU hardware.
- **Human-Friendly Activity View**: Translates raw processes into clear activity cards (training, inference, ComfyUI queues, containers, tmux sessions).
- **Privacy & Safety First**:
  - 100% local execution; configs live in `~/.server-monitor/config.json`.
  - Read-only by default; Management Mode requires explicit confirmation and logs actions locally.
  - One-click **Hide IP** toggle for safe screenshots and screen recordings.

---

## Quick Start

### Prerequisites

- **Local machine**: Python 3.8+ and `ssh` (built into Windows 10/11, macOS, and Linux).
- **Target servers**:
  - Linux: SSH access (key-based / passwordless) + `python3`.
  - Windows: OpenSSH Server enabled + key-based SSH login.

### Run

```bash
git clone https://github.com/fineok911/server-monitor.git
cd server-monitor
python3 server_monitor.py
```

Or use the one-click launcher for your OS:
- **Windows**: Double-click `start.bat`
- **macOS**: Double-click `start.command`
- **Linux**: `./start.sh`

Your browser will automatically open `http://127.0.0.1:18765` with the interactive setup wizard.

---

## License

[MIT](LICENSE)
