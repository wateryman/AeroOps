# SSH 免密连接与 Windows 被控端配置指南

Server Monitor 通过本机 SSH 连接你的服务器，无需在远程安装任何监控服务。只需确保本机可以 **免密 SSH** 登录目标服务器即可。

---

## 一、配置 Linux 服务器免密登录

### 第 1 步：在本机生成 SSH 密钥（如果已有 `~/.ssh/id_ed25519`，可跳过）

打开终端（Windows 打开 PowerShell，macOS / Linux 打开 Terminal），执行：

```bash
ssh-keygen -t ed25519 -C "server-monitor"
```

一路按回车（Enter）使用默认路径和空密码即可。

### 第 2 步：把公钥上传到目标服务器

- **macOS / Linux**：
  ```bash
  ssh-copy-id 用户名@服务器IP
  # 如果 SSH 端口不是 22（例如 2222）：
  ssh-copy-id -p 2222 用户名@服务器IP
  ```

- **Windows (PowerShell)**：
  ```powershell
  type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh 用户名@服务器IP "mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
  ```

输入一次服务器登录密码即可完成配置。

### 第 3 步：验证免密登录

```bash
ssh 用户名@服务器IP "hostname"
```

如果直接输出了服务器主机名且**不再要求输入密码**，说明配置成功！

---

## 二、使用 `~/.ssh/config` 管理多台服务器（强烈推荐）

如果服务器有自定义端口、跳板机（JumpHost）或不同密钥，建议在 `~/.ssh/config`（Windows 为 `C:\Users\<你的用户名>\.ssh\config`）中统一配置别名：

```sshconfig
Host gpu-01
    HostName 192.0.2.10
    User ubuntu
    Port 22
    IdentityFile ~/.ssh/id_ed25519

Host gpu-behind-jump
    HostName 10.0.0.5
    User ubuntu
    ProxyJump jump-host
```

配置完成后，Server Monitor 的引导程序会自动扫描到 `gpu-01`、`gpu-behind-jump`，点击即可一键导入！

---

## 三、监控 Windows 电脑（开启 OpenSSH Server）

如果你想用 Server Monitor 监控一台装有显卡的 Windows 10/11 电脑：

1. 在**被监控的 Windows 电脑**上，右键开始菜单 → 打开 **终端（管理员） / PowerShell（管理员）**，依次执行：
   ```powershell
   Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
   Start-Service sshd
   Set-Service -Name sshd -StartupType Automatic
   ```
2. 将主控电脑的公钥（`~/.ssh/id_ed25519.pub` 里的那一行文本）复制到被控 Windows 电脑：
   - 如果登录账号是 **管理员账户**：追加到 `C:\ProgramData\ssh\administrators_authorized_keys`
   - 如果登录账号是 **普通用户**：追加到 `C:\Users\<用户名>\.ssh\authorized_keys`
3. 修复管理员公钥文件权限（仅管理员账户需要，在被控 Windows 管理员 PowerShell 中运行）：
   ```powershell
   icacls.exe "C:\ProgramData\ssh\administrators_authorized_keys" /inheritance:r /grant "Administrators:F" /grant "SYSTEM:F"
   ```
4. 在主控电脑测试连接：
   ```bash
   ssh 用户名@Windows电脑IP "hostname"
   ```
5. 在 Server Monitor 添加该服务器时，将「服务器系统」选择为 **Windows 10 / 11 (OpenSSH)** 即可。
