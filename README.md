# Gemini-Bridge-Tailscale

把 Windows 本机指定文件夹接入 Gemini 网页版「自定义应用」的轻量级工具，包含本机 MCP 文件服务、Tailscale Funnel 公网转发脚本以及支持 **Chrome / Edge / Helium** 的浏览器管理扩展。

```text
Gemini 网页 → Google 云端 → Tailscale Funnel（HTTPS）→ 本机 MCP 服务（127.0.0.1）→ 授权文件夹
```

---

## 一、使用前准备

1. **Windows 环境**：安装 Python 3.11+ 与 [Tailscale](https://tailscale.com/download/windows)（可用 `winget install --id Tailscale.Tailscale --exact` 安装）。
2. **启用 Tailscale Funnel**：登录 Tailscale 后，在管理后台启用 MagicDNS、HTTPS 及当前设备的 Funnel 权限。
3. **准备共享目录**：建议新建一个独立目录（例如 `I:\GeminiFiles`），只放允许 Gemini 读取或编辑的文件。
4. **确认 Gemini 权限**：在 [Gemini 网页](https://gemini.google.com/) 的「已连接的应用 / 连接器」中能看到「添加自定义应用」入口。

---

## 二、安装依赖

在项目根目录打开普通 PowerShell，创建虚拟环境并安装依赖：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
New-Item -ItemType Directory -Force 'I:\GeminiFiles' | Out-Null
```

---

## 三、启动方式

提供**浏览器扩展**（推荐，图形界面一键启停与审批）和**命令行**两种方式，二选一即可。

> **端口说明**：浏览器扩展管理的服务固定监听 **`18765`**（后台静默启动、不弹终端窗口，停止时优先优雅退出）；命令行直接启动默认监听 **`8765`**。

### 方式 A：通过浏览器扩展管理（推荐，支持 Chrome / Edge / Helium）

#### 1. 加载扩展

1. Chrome / Helium 打开 `chrome://extensions`，Edge 打开 `edge://extensions`，开启右上角 **开发者模式**。
2. 点击 **加载已解压的扩展程序**，选择本项目的 `extension` 目录。
3. 复制扩展卡片上的 **32 位扩展 ID**。

*(如需重新生成扩展图标，可在项目根目录运行 `python .\extension\generate_icons.py`。)*

#### 2. 注册本机通信宿主

在 **PowerShell 5.1 或 PowerShell 7（`pwsh`）** 中进入项目根目录执行：

```powershell
$ExtensionId = '<替换为你的32位扩展ID>'

# 预览将要写入的注册表项（可选）
.\native\register.ps1 -ExtensionId $ExtensionId -Browser Chrome -WhatIf

# 正式注册（按需改为 Edge 或 Helium，也支持数组如 Chrome, Edge）
.\native\register.ps1 -ExtensionId $ExtensionId -Browser Chrome
```

> 如果在多个浏览器中加载得到的扩展 ID 不同，请分别用各自的 ID 执行一次注册。脚本会将 `native\host.exe` 编译为无窗口可执行文件，避免调用宿主时闪烁命令行窗口。更多细节见 [native/USAGE.md](native/USAGE.md)。

#### 3. 在弹窗中启动服务

1. 点击浏览器工具栏上的 **Gemini Tailscale MCP** 图标，点击右上角刷新按钮确认本机宿主已连通。
2. 输入共享目录（例如 `I:\GeminiFiles`），按需开启 **启动时允许写入**。
3. 依次点击 **启动服务** → **开启 Funnel** → **复制连接地址**。

*(首次开启 Funnel 若提示需要授权或提权，按提示在 PowerShell 中交互运行一次 `tailscale funnel --bg --https=443 http://127.0.0.1:18765` 完成授权，再回到弹窗刷新即可。若 Tailscale 在其他端口配置了 Serve/Funnel，只要未占用 443 根路径 `/`，均可正常共存。)*

---

### 方式 B：命令行手动启动

#### 1. 复制连接地址并启动文件服务

```powershell
$McpPublicHost = (tailscale status --json | ConvertFrom-Json).Self.DNSName.TrimEnd('.')

# 将带凭证的连接地址复制到剪贴板
.\.venv\Scripts\python.exe .\server.py --root 'I:\GeminiFiles' --public-host $McpPublicHost --copy-url

# 前台启动服务（默认只读；需要写入权限加 --write；可用 --ignore 排除目录或文件）
.\.venv\Scripts\python.exe .\server.py --root 'I:\GeminiFiles' --public-host $McpPublicHost
```

#### 2. 开启 Tailscale Funnel

另开一个 PowerShell 窗口将公网 HTTPS 443 转发到本机 `8765`：

```powershell
.\tailscale-proxy.ps1 -Mode Funnel
# 或直接运行：tailscale funnel --https=443 http://127.0.0.1:8765
```

使用结束后，在两个终端分别按 `Ctrl+C` 停止；如果此前开启了后台 Funnel，可用 `tailscale funnel --https=443 off` 关闭。局域网/tailnet 内部客户端可使用 `-Mode Serve`。

---

## 四、接入 Gemini 网页

1. 打开 [Gemini 网页](https://gemini.google.com/) → **已连接的应用 / 连接器** → **添加自定义应用**。
2. 将刚才复制的完整 MCP 地址粘贴进去（地址含随机访问凭证，请勿泄露）。
3. 在新对话中输入 `@` 选中该应用，即可让 Gemini 浏览或编辑授权目录中的文件。
4. 如果从只读切换到可写模式后 Gemini 仍只显示只读工具，移除该连接后用原地址重新添加即可刷新工具清单。

### 可选：开启 Gemini 网页自动确认

扩展弹窗底部提供「Gemini 网页自动确认」功能（默认关闭）：

1. 为你的 Gemini 自定义应用取一个**唯一名称**。
2. 在弹窗中填入该确切名称（区分大小写），打开 **自动点击「允许一次」** 并点击 **保存网页设置**。
3. 仅当原生确认卡的来源名称、已知文件工具和单次授权按钮全部匹配时才会自动点击；回收、恢复和命令执行等高风险操作始终保留手动确认。

---

## 五、工具能力、忽略规则与本机审批

| 权限级别 | 支持的操作 | 执行方式 |
| --- | --- | --- |
| **默认只读** | `list_directory`、`read_text`（≤256 KiB）、`search_text`、`stat_path` | 直接执行 |
| **`--write` 写入** | `write_text`、`edit_text`、`make_directory`、`copy_file`（≤128 MiB）、`move_file` | 直接执行 |
| **`--write` 高风险操作** | `trash_file`（移入 `.mcp-recycle`）、`restore_file`、`run_command`（最长 30 秒） | **需在本机审批后执行** |

安全边界：所有路径相对共享根目录（`.` 表示根目录），自动拒绝绝对路径、越界路径、NTFS 备用数据流、特殊设备名、重解析点和多重硬链接。

### 忽略规则（`.mcpignore` / `--ignore`）

在共享根目录放置 `.mcpignore` 文件（每行一条规则，支持 `#` 注释、`*` 通配符以及以 `/` 结尾的目录规则），或启动 `server.py` 时重复传入 `--ignore`，被匹配的文件和目录会从列表和搜索中隐藏并禁止读写：

```text
# .mcpignore 示例
.git/
node_modules/
.env
*.secret
```

`.mcpignore` 文件本身受保护，无法被 Gemini 远程修改。

### 本机审批（扩展弹窗 / 终端二选一）

当 Gemini 发起 `run_command`、`trash_file` 或 `restore_file` 时，先在 Gemini 网页点击「允许一次」，然后在本机任选一种方式核对并放行：

1. **在浏览器扩展弹窗中审批（推荐）**：打开扩展弹窗，顶部的 **「待审批」** 卡片会每 3 秒自动刷新待审批请求，展示目录、参数和剩余有效时间，核对后直接点击 **批准一次** 或 **拒绝**。
2. **在 PowerShell 终端中审批**：使用 Gemini 返回的 32 位 `request_id` 运行：

```powershell
# 扩展启动的服务（默认端口 18765）
.\.venv\Scripts\python.exe .\approve_command.py <request_id> --port 18765

# 命令行启动的服务（端口 8765）
.\.venv\Scripts\python.exe .\approve_command.py <request_id> --port 8765
```

核对终端显示的实际可执行文件路径、参数和工作目录后，输入 `APPROVE` 即可单次放行。

### 可选：为少量系统命令配置自动审批规则

规则默认关闭，仅保存在 `%LOCALAPPDATA%\GeminiTailscaleMCP\command-rules.json`，目前仅支持系统目录中的 `hostname.exe` 和 `whoami.exe`（Git、PowerShell、Python、脚本等一律保持手动审批）：

```powershell
$McpRoot = 'I:\GeminiFiles'
$Exe = "$env:SystemRoot\System32\hostname.exe"

.\.venv\Scripts\python.exe .\command_rules.py --root $McpRoot add --cwd '.' -- $Exe
.\.venv\Scripts\python.exe .\command_rules.py --root $McpRoot enable
.\.venv\Scripts\python.exe .\command_rules.py --root $McpRoot list
```

使用 `disable` 可暂停自动规则，`remove --cwd '.' -- $Exe` 可移除单条规则。

---

## 六、常用维护

- **撤销 / 轮换连接地址**：先停止 MCP 服务，删除 `%LOCALAPPDATA%\GeminiTailscaleMCP\endpoint.key`，重启服务后重新复制连接地址并在 Gemini 中更新。
- **修改共享目录或写入权限**：需先停止服务，修改参数后再重新启动。

---

## 七、项目结构

| 路径 | 说明 |
| --- | --- |
| `server.py`、`windows_files.py` | Streamable HTTP MCP 服务、`.mcpignore` 过滤与 Windows NTFS 安全文件操作 |
| `command_runner.py`、`approve_command.py`、`command_rules.py` | 高风险操作队列、本机审批与精确命令规则 |
| `extension/` | Chrome / Edge / Helium 浏览器扩展源码、图标与[安装说明](extension/INSTALL.md) |
| `native/` | Windows Native Messaging 宿主组件与[注册说明](native/USAGE.md) |
| `tailscale-proxy.ps1` | Tailscale Funnel / Serve 快捷启动脚本 |

*注：`extension/consent_detector.js` 来自 Gemini Bridge v0.1.9，遵循 MIT 许可证（见 `extension/LICENSE.Gemini-Bridge`）。*
