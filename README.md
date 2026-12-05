# AGY Hydrogen Bridge

将云端 **Gemini Web (Neon)** 与本地 **Antigravity (Hydrogen)** 无缝连接的轻量级 MCP Bridge。  
让云端 Gemini 承担「架构规划、任务拆解与代码验收」，让本地 Antigravity Hydrogen 在你的真实工作区中完成「代码编写、测试运行与命令执行」。

> **完整搭建复盘与踩坑指南**：如果你正在搭建或排查类似架构，强烈建议先阅读 [docs/SETUP_JOURNEY_AND_LESSONS.md](docs/SETUP_JOURNEY_AND_LESSONS.md)，其中详细记录了从零部署过程中遇到的 9 个典型问题与根治方案。

---

## 架构总览

```mermaid
flowchart LR
    U["用户 (Chat / Task 模式)"] --> N["Gemini Web (Neon)\n架构规划 / 拆解 / 验收"]
    N -- "Streamable HTTP MCP\n(高熵路径密钥)" --> DT["Microsoft Dev Tunnels\n公网 HTTPS 隧道"]
    DT -- "转发至 127.0.0.1:8765" --> MCP["本地 FastMCP Bridge\n(agy_bridge_mcp.py)"]
    MCP -- "subprocess + JSON 输出\n(--dangerously-skip-permissions)" --> AGY["本地 Antigravity CLI\n(agy.exe / Hydrogen)"]
    AGY -- "读写代码 / Git / 运行测试" --> WS["本地工作区\n(AGY_WORKSPACE_ROOT)"]
```

---

## 核心特性

1. **6 大 MCP 工具闭环协作**

   | 工具名称 | 类型 | 核心职责 | 关键设计 |
   | --- | --- | --- | --- |
   | `list_projects` | 只读 | 列出工作区自动发现项目与 `projects.json` 登记项目 | 支持热加载，无需重启服务 |
   | `create_project` | 写入 | 在工作区下一级规范创建英文短横线命名项目 | 校验 Windows 保留名，自动 `git init` 并登记 |
   | `inspect_workspace` | 只读 | 查看 `tree`、`git_status`、`git_diff` 与 `read_file` | 严格路径越界防护与字符截断保护 |
   | `submit_hydrogen_task` | 执行 | 异步向本地 Hydrogen 派发任务并立即返回 `job_id` | 支持 `conversation_id` 续接上下文，避免云端超时 |
   | `get_task_result` | 只读 | 短轮询查询任务状态与输出（单次上限 25 秒） | 内置**空响应失败告警**，防止无头取消误报成功 |
   | `cancel_task` | 控制 | 强制终止运行中的后台 Hydrogen 进程 | 防止失控任务持续占用本地资源 |

2. **单窗口静默后台与实时合并日志**
   - 通过 `scripts/start_bridge.bat` / `scripts/start_bridge.ps1` 一键启动：
     - 自动禁用 Windows 控制台快速编辑模式，根治鼠标误点导致进程冻结；
     - 清理残留 8765 端口与旧 `devtunnel` 进程；
     - 使用 `Start-Process -WindowStyle Hidden` 静默后台启动 MCP 与 Dev Tunnel；
     - 4 个独立日志文件落盘（`logs/mcp.out.log`、`mcp.err.log`、`tunnel.out.log`、`tunnel.err.log`），并在主控台以 UTF-8 `FileShare.ReadWrite` 增量合并输出 `[MCP]` / `[TUNNEL]`；
     - 启动时自动通过 `curl.exe` 对公网地址执行 HTTP 连通性自检，支持按 `Q` 或 `Ctrl+C` 一键全停。

3. **安全边界设计**
   - **高熵 URL 密钥**：MCP 端点挂载在 `/mcp/<MCP_SECRET_PATH>`，无密钥无法触达服务。
   - **工作区路径隔离**：所有路径均经 `resolve()` 与父目录包含校验，严禁越界读写项目外文件。
   - **最小提权面**：`skip_permissions`（`--dangerously-skip-permissions`）仅在本地配置文件与环境变量中控制，**刻意不暴露为云端 MCP 工具参数**，防止模型提示词注入提权。
   - **零配置泄露**：个人配置文件 `config/bridge.config.ps1` 与 `config/projects.json` 均已加入 `.gitignore`。

4. **Skill 持久化工作流**
   - 提供标准 `skills/agy-hydrogen-workflow/SKILL.md` 模板，相比单次 Gem 指令可跨对话自动触发，固化「建项目 / 查现状 -> 派发 Hydrogen -> 短轮询 -> 只读验收 -> `conversation_id` 返工」双代理闭环。

---

## 目录结构

```text
agy-hydrogen-bridge/
├── agy_bridge_mcp.py                 # FastMCP Bridge 主服务（6 个工具 + 异步任务管理）
├── requirements.txt                  # Python 依赖清单（Python 3.10+）
├── .gitignore                        # 忽略 logs/、个人配置、密钥与缓存
├── config/
│   ├── bridge.config.example.ps1     # 个人启动配置模板（复制为 bridge.config.ps1 使用）
│   └── projects.example.json         # 项目登记模板（复制为 projects.json 使用）
├── scripts/
│   ├── start_bridge.ps1              # 单窗口静默后台启动与实时合并日志控制器
│   └── start_bridge.bat              # Windows 双击快捷启动入口
├── skills/
│   └── agy-hydrogen-workflow/
│       └── SKILL.md                  # 可直接导入 Gemini 的双代理协作 Skill 模板
└── docs/
    └── SETUP_JOURNEY_AND_LESSONS.md  # 从零搭建全过程复盘与 9 条避坑经验
```

---

## 快速上手指南

### 第一步：环境准备
- **操作系统**：Windows 10 / 11（PowerShell 5.1+）
- **本地执行端**：已安装 Antigravity CLI（确保 `%LOCALAPPDATA%\agy\bin\agy.exe` 可用，或通过环境变量 `AGY_EXE` 指定）
- **Python 环境**：**Python 3.10+**（建议使用独立的 Conda 环境或 `.venv`，避免误用旧版 Python 3.7）
- **Git**：已安装 `git` 并可在命令行调用
- **Dev Tunnels CLI**：安装 Microsoft `devtunnel.exe`

安装依赖：
```powershell
# 建议使用您的 Python 3.10+ 环境
D:\Path\To\Python310\python.exe -m pip install -r requirements.txt
```

安装 `devtunnel`（国内网络建议指定 `--source winget` 跳过易超时的 `msstore` 源）：
```powershell
winget install Microsoft.devtunnel --source winget
```
> 若 `winget` 仍受限，可通过代理从微软官方直链下载单文件 `devtunnel.exe` 放入仓库根目录或 `PATH` 中，详见 [SETUP_JOURNEY_AND_LESSONS.md](docs/SETUP_JOURNEY_AND_LESSONS.md#1-dev-tunnel-%E5%AE%89%E8%A3%85%E7%BD%91%E7%BB%9C%E5%8F%97%E9%98%BB%E9%81%BF%E5%9D%91)。

### 第二步：创建并固定 Dev Tunnel
若本机需要代理访问外网，先在当前终端临时注入代理（注意保留 `NO_PROXY`）：
```powershell
$env:HTTP_PROXY  = "http://127.0.0.1:7890"
$env:HTTPS_PROXY = "http://127.0.0.1:7890"
$env:NO_PROXY    = "localhost,127.0.0.1"

# 1. 登录微软或 GitHub 账号
devtunnel user login

# 2. 创建允许匿名访问的持久化隧道（由高熵 SecretPath 负责鉴权）
devtunnel create agy-mcp --allow-anonymous

# 3. 映射本地 8765 HTTP 端口
devtunnel port create agy-mcp -p 8765 --protocol http

# 4. 查看分配的公网域名（记下类似 https://<tunnel-id>-8765.<region>.devtunnels.ms 的地址）
devtunnel show agy-mcp
```

### 第三步：填写个人配置文件
1. 复制配置模板：
```powershell
Copy-Item config\bridge.config.example.ps1 config\bridge.config.ps1
Copy-Item config\projects.example.json config\projects.json
```
2. 生成 32 位高熵随机密钥（可直接在 PowerShell 运行）：
```powershell
-join ((48..57 + 65..90 + 97..122) | Get-Random -Count 32 | ForEach-Object {[char]$_})
```
3. 编辑 `config\bridge.config.ps1`，填入：
   - `$PythonExe`：你的 Python 3.10+ 解释器绝对路径
   - `$SecretPath`：刚生成的 32 位随机密钥
   - `$ProxyUrl`：你的本地代理地址（无代理可留空 `""`）
   - `$PublicUrl`：`https://<你的tunnel-id>-8765.<region>.devtunnels.ms/mcp/$SecretPath`
   - `$WorkspaceRoot`：统一工作区根目录（例如 `D:\agy-workspace`）

### 第四步：一键启动与公网自检
双击 `scripts\start_bridge.bat`，或在终端执行：
```powershell
.\scripts\start_bridge.ps1
```
启动脚本会自动完成：
1. 清理占用 `8765` 端口或残留的 `devtunnel` 进程；
2. 后台启动 `agy_bridge_mcp.py` 并等待 `127.0.0.1:8765` 就绪；
3. 后台启动 `devtunnel host agy-mcp`；
4. 使用 `curl.exe` 向 `$PublicUrl` 发送探测请求，返回 HTTP `200` 或 `400`（MCP 协议拒绝空 `{}` 请求的正常状态码）即代表公网链路已彻底打通；
5. 实时合并输出 `[MCP]` 与 `[TUNNEL]` 日志。使用完毕按 **`Q`** 键或 **`Ctrl+C`** 即可一键关闭全部后台进程。

### 第五步：绑定 Gemini Connected Apps
1. 打开 **Gemini Web** -> **Settings / Connected Apps（已连接的应用）** -> 添加自定义 MCP Server；
2. 名称可填 `Agy Hydrogen Bridge`（后续在对话中使用 `@Agy Hydrogen Bridge` 唤醒）；
3. **Server URL** 填写你的完整公网地址：
   `https://<tunnel-id>-8765.<region>.devtunnels.ms/mcp/<你的SecretPath>`
4. 认证方式选择 **None**（鉴权已内嵌在高熵 URL 路径中），保存并测试连接即可列出 6 个工具。

### 第六步：导入协作 Skill
将 [skills/agy-hydrogen-workflow/SKILL.md](skills/agy-hydrogen-workflow/SKILL.md) 中的内容按需替换占位符（如工作区路径、Python 3.10+ 路径）后，导入为 Gemini Web Skill（或 Gem 指令），即可让 Neon 自动遵循「建项目 -> 派发 Hydrogen -> 轮询结果 -> 只读验收 -> 返工迭代」的闭环流程。

### 第七步：Chat 模式与 Task 模式使用建议
- **Chat 模式（推荐日常开发）**：适合多轮探讨方案、观察每轮执行进展与增量验收。
- **Task 模式（适合后台批量/长时任务）**：
  - 建议预先将 `@Agy Hydrogen Bridge` 的工具调用设为「始终允许」，避免中途等待人工确认阻塞；
  - 任务期间保持本地电脑**不休眠、不断网**，并确保启动控制台中 `[MCP]` 与 `[TUNNEL]` 均处于运行状态。

---

## 环境变量参考（`agy_bridge_mcp.py`）

若不通过 `scripts/start_bridge.ps1` 直接运行 `agy_bridge_mcp.py`，可通过以下环境变量配置：

| 环境变量 | 说明 | 默认值 |
| --- | --- | --- |
| `MCP_SECRET_PATH` | URL 路径高熵密钥 | 每次启动随机生成（建议显式固定） |
| `AGY_BRIDGE_PORT` | 本地监听端口（兼容 `MCP_PORT`） | `8765` |
| `AGY_BRIDGE_HOST` | 本地监听主机 | `127.0.0.1` |
| `AGY_WORKSPACE_ROOT` | 新建与自动发现项目的工作区总目录 | `~/agy-workspace` |
| `AGY_PROJECTS_CONFIG` | 项目登记 JSON 文件路径（兼容 `AGY_PROJECTS_FILE`） | `config/projects.json` |
| `AGY_PROXY_URL` | 传递给子进程 `agy.exe` 的 HTTP 代理（可选） | `""`（直连） |
| `AGY_DEFAULT_SKIP_PERMISSIONS` | 是否默认附加 `--dangerously-skip-permissions` | `true` |
| `AGY_DEFAULT_MODEL` | 默认执行模型 | `gemini-4-hydrogen-high` |
| `AGY_EXE` | `agy.exe` 可执行文件路径 | 自动从 `PATH` 或 `%LOCALAPPDATA%\agy\bin\agy.exe` 查找 |
