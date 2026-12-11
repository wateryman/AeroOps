#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SSH Terminal, Local Terminal, and SFTP Manager for OpenXTerm.

Uses Paramiko for cross-platform SSH PTY & SFTP (works identically on Windows, macOS, Linux
with both SSH key auth / ~/.ssh/config and password auth), plus pywinpty / pty for Local Shell.
"""
import getpass
import io
import os
import pathlib
import posixpath
import stat
import sys
import threading
import time

try:
    import paramiko
    HAS_PARAMIKO = True
except ImportError:
    paramiko = None
    HAS_PARAMIKO = False

IS_WIN = sys.platform == "win32"

if IS_WIN:
    try:
        from winpty import PtyProcess as WinPtyProcess
        HAS_LOCAL_PTY = True
    except ImportError:
        WinPtyProcess = None
        HAS_LOCAL_PTY = False
else:
    try:
        import fcntl
        import pty
        import select
        import struct
        import termios
        HAS_LOCAL_PTY = True
    except ImportError:
        HAS_LOCAL_PTY = False


def resolve_ssh_params(server_cfg: dict, override_password: str = "") -> dict:
    """Resolve host, port, username, password, key_filename, proxy_command from server_cfg + ~/.ssh/config."""
    ssh_target = str(server_cfg.get("ssh") or "").strip()
    user = ""
    host_alias = ssh_target
    port = None

    if "@" in host_alias:
        user, host_alias = host_alias.split("@", 1)
    if ":" in host_alias and not host_alias.startswith("["):
        parts = host_alias.rsplit(":", 1)
        if parts[1].isdigit():
            host_alias = parts[0]
            port = int(parts[1])

    hostname = host_alias
    identity_files = []
    proxy_cmd = None

    # Parse ~/.ssh/config if available
    ssh_config_path = pathlib.Path.home() / ".ssh" / "config"
    if HAS_PARAMIKO and ssh_config_path.is_file():
        try:
            cfg = paramiko.SSHConfig()
            with ssh_config_path.open("r", encoding="utf-8", errors="ignore") as f:
                cfg.parse(f)
            looked = cfg.lookup(host_alias)
            if looked.get("hostname"):
                hostname = looked["hostname"]
            if not user and looked.get("user"):
                user = looked["user"]
            if port is None and looked.get("port"):
                try:
                    port = int(looked["port"])
                except ValueError:
                    pass
            if looked.get("identityfile"):
                for p in looked["identityfile"]:
                    expanded = str(pathlib.Path(p).expanduser())
                    if os.path.isfile(expanded):
                        identity_files.append(expanded)
            if looked.get("proxycommand"):
                proxy_cmd = looked["proxycommand"]
            elif looked.get("proxyjump"):
                jump = looked["proxyjump"].strip()
                if jump and jump.lower() != "none":
                    ssh_exe = "ssh"
                    proxy_cmd = f"{ssh_exe} -W {hostname}:{port or 22} {jump}"
        except Exception:
            pass

    # Explicit server_cfg overrides
    if server_cfg.get("port"):
        try:
            port = int(server_cfg["port"])
        except (ValueError, TypeError):
            pass
    if server_cfg.get("user"):
        user = str(server_cfg["user"]).strip()
    if server_cfg.get("keyPath"):
        kp = str(pathlib.Path(str(server_cfg["keyPath"]).strip()).expanduser())
        if os.path.isfile(kp):
            identity_files.insert(0, kp)

    password = override_password if override_password else str(server_cfg.get("password") or "")
    if not user:
        try:
            user = getpass.getuser()
        except Exception:
            user = "root"

    return {
        "hostname": hostname,
        "port": port or 22,
        "username": user,
        "password": password or None,
        "key_filename": identity_files or None,
        "proxy_command": proxy_cmd,
    }


def open_paramiko_client(server_cfg: dict, override_password: str = "", timeout: float = 10.0):
    """Create and connect a Paramiko SSHClient for the given server configuration."""
    if not HAS_PARAMIKO:
        raise RuntimeError("未安装 paramiko 库，请运行: pip install paramiko")

    params = resolve_ssh_params(server_cfg, override_password=override_password)
    if not params["hostname"]:
        raise ValueError("SSH 主机地址为空")

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    connect_kwargs = {
        "hostname": params["hostname"],
        "port": params["port"],
        "username": params["username"],
        "timeout": timeout,
        "banner_timeout": timeout,
        "auth_timeout": timeout,
        "allow_agent": True,
        "look_for_keys": True,
    }
    if params["password"]:
        connect_kwargs["password"] = params["password"]
        connect_kwargs["passphrase"] = params["password"]
    if params["key_filename"]:
        connect_kwargs["key_filename"] = params["key_filename"]
    if params["proxy_command"]:
        connect_kwargs["sock"] = paramiko.ProxyCommand(params["proxy_command"])

    try:
        client.connect(**connect_kwargs)
    except Exception:
        try:
            client.close()
        except Exception:
            pass
        raise

    transport = client.get_transport()
    if transport:
        transport.set_keepalive(15)
    return client


def test_ssh_paramiko(server_cfg: dict) -> dict:
    """Test SSH connection via Paramiko (supports password & custom port & key)."""
    if not HAS_PARAMIKO:
        return {"ok": False, "msg": "未安装 paramiko，无法使用密码/自定义端口连接，请运行 pip install paramiko"}
    try:
        client = open_paramiko_client(server_cfg, timeout=8.0)
    except paramiko.AuthenticationException:
        return {"ok": False, "msg": "认证失败：密码错误或 SSH 公钥未配置到目标服务器。"}
    except Exception as e:
        return {"ok": False, "msg": f"SSH 连接失败：{e}"}

    try:
        is_win = server_cfg.get("os") == "windows"
        if is_win:
            cmd = (
                'powershell -NoProfile -NonInteractive -Command '
                '"$h=$env:COMPUTERNAME; $g=\'\'; '
                'if(Get-Command nvidia-smi -EA SilentlyContinue){'
                '$g=(nvidia-smi --query-gpu=name --format=csv,noheader 2>$null | Select-Object -First 4) -join \'; \'}; '
                'Write-Output \\"HOST=$h\\"; Write-Output \\"GPU=$g\\""'
            )
        else:
            cmd = (
                'echo "HOST=$(hostname 2>/dev/null)"; '
                'echo "PY3=$(command -v python3 2>/dev/null || echo MISSING)"; '
                'if command -v nvidia-smi >/dev/null 2>&1; then '
                '  echo "GPU=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -n 4 | tr "\\n" ";")"; '
                'elif command -v npu-smi >/dev/null 2>&1; then '
                '  echo "NPU=Ascend NPU"; '
                'fi'
            )
        _, stdout, _ = client.exec_command(cmd, timeout=8)
        out = stdout.read().decode("utf-8", "replace").strip()
    finally:
        client.close()

    info = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip()

    gpu_raw = info.get("GPU", "").strip("; ")
    npu_raw = info.get("NPU", "").strip()
    gpu_hint = ""
    kind = "gpu"
    if gpu_raw:
        parts = [p.strip().replace("NVIDIA GeForce ", "").replace("NVIDIA ", "") for p in gpu_raw.split(";") if p.strip()]
        if parts:
            gpu_hint = f"{len(parts)}×{parts[0]}" if len(set(parts)) == 1 else parts[0]
    elif npu_raw:
        gpu_hint = npu_raw
        kind = "npu"
    else:
        kind = "cpu"

    host = info.get("HOST") or server_cfg.get("ssh", "")
    summary = f"连接成功！主机：{host}"
    if gpu_hint:
        summary += f" · 检测到硬件：{gpu_hint}"
    else:
        summary += " · 通用服务器（未检测到 GPU / NPU）"

    return {
        "ok": True,
        "msg": summary,
        "hostname": info.get("HOST") or "",
        "gpuHint": gpu_hint,
        "kind": kind,
    }


class SSHTerminalSession:
    """Interactive SSH PTY session bridged to a WebSocket callback."""

    def __init__(self, server_cfg: dict, on_output, on_close, cols: int = 120, rows: int = 32, password: str = ""):
        self.server_cfg = server_cfg
        self.on_output = on_output
        self.on_close = on_close
        self.cols = max(20, min(400, int(cols or 120)))
        self.rows = max(5, min(200, int(rows or 32)))
        self.password = password
        self.client = None
        self.channel = None
        self._closed = False
        self._reader_thread = None

    def start(self):
        self.client = open_paramiko_client(self.server_cfg, override_password=self.password, timeout=12.0)
        self.channel = self.client.invoke_shell(
            term="xterm-256color",
            width=self.cols,
            height=self.rows,
        )
        self.channel.settimeout(0.05)
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

    def _read_loop(self):
        try:
            while not self._closed and self.channel and not self.channel.closed:
                try:
                    data = self.channel.recv(4096)
                    if not data:
                        break
                    self.on_output(data.decode("utf-8", "replace"))
                except Exception as e:
                    if "timed out" in str(e).lower() or isinstance(e, TimeoutError):
                        continue
                    if self.channel.exit_status_ready():
                        break
                    time.sleep(0.02)
        finally:
            self.close()
            try:
                self.on_close("SSH 会话已结束")
            except Exception:
                pass

    def write(self, data: str):
        if self._closed or not self.channel or self.channel.closed:
            return
        try:
            self.channel.sendall(data.encode("utf-8"))
        except Exception:
            self.close()

    def resize(self, cols: int, rows: int):
        if self._closed or not self.channel or self.channel.closed:
            return
        try:
            self.cols = max(20, min(400, int(cols)))
            self.rows = max(5, min(200, int(rows)))
            self.channel.resize_pty(width=self.cols, height=self.rows)
        except Exception:
            pass

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self.channel:
                self.channel.close()
        except Exception:
            pass
        try:
            if self.client:
                self.client.close()
        except Exception:
            pass


class LocalTerminalSession:
    """Interactive Local Shell PTY session (PowerShell on Windows, $SHELL on macOS/Linux)."""

    def __init__(self, on_output, on_close, cols: int = 120, rows: int = 32):
        self.on_output = on_output
        self.on_close = on_close
        self.cols = max(20, min(400, int(cols or 120)))
        self.rows = max(5, min(200, int(rows or 32)))
        self._closed = False
        self._proc = None
        self._master_fd = None
        self._child_pid = None

    def start(self):
        if not HAS_LOCAL_PTY:
            raise RuntimeError("本机终端需要 pywinpty（Windows）或标准 pty（macOS/Linux）。")

        if IS_WIN:
            shell = "powershell.exe -NoLogo"
            self._proc = WinPtyProcess.spawn(
                shell,
                dimensions=(self.rows, self.cols),
                cwd=str(pathlib.Path.home()),
            )
            threading.Thread(target=self._read_loop_win, daemon=True).start()
        else:
            pid, fd = pty.fork()
            if pid == 0:
                os.chdir(str(pathlib.Path.home()))
                env = os.environ.copy()
                env["TERM"] = "xterm-256color"
                shell = env.get("SHELL") or "/bin/bash"
                if not os.path.exists(shell):
                    shell = "/bin/sh"
                os.execvpe(shell, [shell], env)
            self._child_pid = pid
            self._master_fd = fd
            self.resize(self.cols, self.rows)
            threading.Thread(target=self._read_loop_unix, daemon=True).start()

    def _read_loop_win(self):
        try:
            while not self._closed and self._proc and self._proc.isalive():
                try:
                    data = self._proc.read(4096)
                    if not data:
                        break
                    self.on_output(data)
                except EOFError:
                    break
                except Exception:
                    time.sleep(0.03)
        finally:
            self.close()
            try:
                self.on_close("本机终端已退出")
            except Exception:
                pass

    def _read_loop_unix(self):
        try:
            while not self._closed and self._master_fd is not None:
                r, _, _ = select.select([self._master_fd], [], [], 0.1)
                if r:
                    try:
                        data = os.read(self._master_fd, 4096)
                        if not data:
                            break
                        self.on_output(data.decode("utf-8", "replace"))
                    except OSError:
                        break
        finally:
            self.close()
            try:
                self.on_close("本机终端已退出")
            except Exception:
                pass

    def write(self, data: str):
        if self._closed:
            return
        try:
            if IS_WIN and self._proc:
                self._proc.write(data)
            elif not IS_WIN and self._master_fd is not None:
                os.write(self._master_fd, data.encode("utf-8"))
        except Exception:
            self.close()

    def resize(self, cols: int, rows: int):
        if self._closed:
            return
        self.cols = max(20, min(400, int(cols)))
        self.rows = max(5, min(200, int(rows)))
        try:
            if IS_WIN and self._proc:
                self._proc.setwinsize(self.rows, self.cols)
            elif not IS_WIN and self._master_fd is not None:
                winsize = struct.pack("HHHH", self.rows, self.cols, 0, 0)
                fcntl.ioctl(self._master_fd, termios.TIOCSWINSZ, winsize)
        except Exception:
            pass

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if IS_WIN and self._proc:
                self._proc.close(force=True)
            elif not IS_WIN and self._master_fd is not None:
                os.close(self._master_fd)
                self._master_fd = None
        except Exception:
            pass


def _format_mode(mode: int) -> str:
    try:
        return stat.filemode(mode)
    except Exception:
        return "----------"


class SFTPManager:
    """Thread-safe SFTP connection pool per server with automatic reconnect."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pool = {}  # server_name -> {"client": ..., "sftp": ..., "sig": ..., "lock": Lock()}

    def _sig(self, server_cfg: dict) -> tuple:
        return (
            server_cfg.get("ssh", ""),
            server_cfg.get("port", ""),
            server_cfg.get("user", ""),
            server_cfg.get("password", ""),
            server_cfg.get("keyPath", ""),
        )

    def _get_entry(self, server_cfg: dict):
        name = server_cfg["name"]
        with self._lock:
            entry = self._pool.get(name)
            if entry is None:
                entry = {"client": None, "sftp": None, "sig": None, "lock": threading.Lock()}
                self._pool[name] = entry
            return entry

    def _ensure_sftp(self, entry: dict, server_cfg: dict):
        sig = self._sig(server_cfg)
        if entry["sftp"] is not None and entry["sig"] == sig:
            try:
                t = entry["client"].get_transport() if entry["client"] else None
                if t and t.is_active():
                    return entry["sftp"]
            except Exception:
                pass
        # Close stale
        self._close_entry(entry)
        client = open_paramiko_client(server_cfg, timeout=12.0)
        sftp = client.open_sftp()
        entry["client"] = client
        entry["sftp"] = sftp
        entry["sig"] = sig
        return sftp

    def _close_entry(self, entry: dict):
        for k in ("sftp", "client"):
            if entry.get(k):
                try:
                    entry[k].close()
                except Exception:
                    pass
                entry[k] = None

    def close_all(self):
        with self._lock:
            for entry in self._pool.values():
                with entry["lock"]:
                    self._close_entry(entry)
            self._pool.clear()

    def _run(self, server_cfg: dict, fn):
        entry = self._get_entry(server_cfg)
        with entry["lock"]:
            try:
                sftp = self._ensure_sftp(entry, server_cfg)
                return fn(sftp)
            except Exception:
                # Retry once on broken pipe / dropped transport
                self._close_entry(entry)
                sftp = self._ensure_sftp(entry, server_cfg)
                return fn(sftp)

    def list_dir(self, server_cfg: dict, path: str = ".") -> dict:
        def _op(sftp):
            target = (path or ".").strip() or "."
            real = sftp.normalize(target)
            items = []
            for attr in sftp.listdir_attr(real):
                is_dir = stat.S_ISDIR(attr.st_mode or 0)
                is_link = stat.S_ISLNK(attr.st_mode or 0)
                full = posixpath.join(real, attr.filename)
                if is_link:
                    try:
                        st = sftp.stat(full)
                        is_dir = stat.S_ISDIR(st.st_mode or 0)
                    except Exception:
                        pass
                items.append({
                    "name": attr.filename,
                    "path": full,
                    "isDir": is_dir,
                    "isLink": is_link,
                    "size": int(attr.st_size or 0),
                    "mtime": int(attr.st_mtime or 0),
                    "mode": _format_mode(attr.st_mode or 0),
                })
            items.sort(key=lambda x: (not x["isDir"], x["name"].lower()))
            parent = posixpath.dirname(real.rstrip("/")) or "/"
            return {"path": real, "parent": parent, "items": items}

        return self._run(server_cfg, _op)

    def read_file(self, server_cfg: dict, path: str, max_bytes: int = 2 * 1024 * 1024) -> dict:
        def _op(sftp):
            st = sftp.stat(path)
            if stat.S_ISDIR(st.st_mode or 0):
                raise ValueError("不能将目录作为文本文件打开")
            if (st.st_size or 0) > max_bytes:
                raise ValueError(f"文件过大（{st.st_size} 字节），超过在线编辑上限 2 MB，请直接下载查看。")
            with sftp.open(path, "rb") as f:
                raw = f.read(max_bytes + 1)
            if b"\x00" in raw[:8192]:
                raise ValueError("检测到二进制文件，不支持文本在线编辑，请使用下载功能。")
            return {
                "path": path,
                "size": len(raw),
                "content": raw.decode("utf-8", "replace"),
            }

        return self._run(server_cfg, _op)

    def write_file(self, server_cfg: dict, path: str, content: str) -> dict:
        def _op(sftp):
            data = content.encode("utf-8")
            with sftp.open(path, "wb") as f:
                f.write(data)
            return {"path": path, "size": len(data)}

        return self._run(server_cfg, _op)

    def download_file(self, server_cfg: dict, path: str) -> tuple:
        def _op(sftp):
            buf = io.BytesIO()
            sftp.getfo(path, buf)
            return posixpath.basename(path) or "download", buf.getvalue()

        return self._run(server_cfg, _op)

    def upload_file(self, server_cfg: dict, remote_dir: str, filename: str, data: bytes) -> dict:
        clean_name = posixpath.basename(filename.replace("\\", "/")).strip()
        if not clean_name or clean_name in (".", ".."):
            raise ValueError("非法文件名")

        def _op(sftp):
            real_dir = sftp.normalize(remote_dir or ".")
            dest = posixpath.join(real_dir, clean_name)
            with sftp.open(dest, "wb") as f:
                f.write(data)
            return {"path": dest, "size": len(data)}

        return self._run(server_cfg, _op)

    def mkdir(self, server_cfg: dict, path: str) -> dict:
        def _op(sftp):
            sftp.mkdir(path)
            return {"path": path}

        return self._run(server_cfg, _op)

    def rename(self, server_cfg: dict, old_path: str, new_path: str) -> dict:
        def _op(sftp):
            sftp.rename(old_path, new_path)
            return {"oldPath": old_path, "newPath": new_path}

        return self._run(server_cfg, _op)

    def delete(self, server_cfg: dict, path: str) -> dict:
        if path.strip() in ("", "/", "/root", "/home", "/etc", "/usr", "/var", "/bin"):
            raise ValueError("拒绝删除系统关键目录")

        def _rm_recursive(sftp, target):
            st = sftp.lstat(target)
            if stat.S_ISDIR(st.st_mode or 0):
                for attr in sftp.listdir_attr(target):
                    _rm_recursive(sftp, posixpath.join(target, attr.filename))
                sftp.rmdir(target)
            else:
                sftp.remove(target)

        def _op(sftp):
            _rm_recursive(sftp, path)
            return {"path": path}

        return self._run(server_cfg, _op)
