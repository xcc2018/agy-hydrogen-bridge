# 搭建复盘与避坑指南（Setup Journey & Lessons Learned）

本文完整复盘「Gemini Web (Neon) + Microsoft Dev Tunnels + 本地 Antigravity (Hydrogen) MCP Bridge」从零搭建、联调测试到工程化重构的全过程，重点沉淀实战中踩过的 **9 个典型深坑与根治方案**，供后续维护和同类方案参考。

---

## 演进时间线概览

```text
Phase 1: 链路打通
  ├─ 安装 devtunnel 遭遇 winget msstore 超时 -> 指定 --source winget / 代理直链下载
  ├─ 代理环境下登录与建立持久化匿名隧道 -> HTTP_PROXY + NO_PROXY
  └─ 公网调通 MCP 遭遇 421 Misdirected Request -> 关闭 DNS Rebinding 保护 + 高熵 URL 密钥

Phase 2: 稳定性与权限闭环
  ├─ 无头模式写文件被取消 & 空响应误报 completed -> 本地 skip_permissions + 空响应失败告警
  ├─ 20s DEADLINE_EXCEEDED 超时排查 -> 禁用快速编辑模式 + stateless_http + 轮询上限控制
  └─ PowerShell 脚本生成踩坑与默认 Python 3.7 陷阱 -> AST 校验 + 显式指定 Python 3.10+

Phase 3: 工程化与双代理实测
  ├─ 从 3 个弹窗重构为 1 个干净主控台 -> WindowStyle Hidden + FileShare.ReadWrite 合并日志
  └─ Gemini Gem 升级为 Skill -> 验证 Chat 模式与 Task 模式全流程闭环
```

---

## 9 大核心经验与避坑详情

### 1. Dev Tunnel 安装网络受阻避坑
- **现象**：在 Windows 终端直接执行 `winget install Microsoft.devtunnel` 时，长时间卡死并报错 `0x80072efd`（连接失败）。
- **根因**：`winget` 默认会同时查询 `msstore`（Microsoft Store）源，在国内或受限网络环境下极易连接超时；而 `winget` 的部分组件也不一定继承终端的 HTTP 代理配置。
- **解法**：
  1. 显式指定仅搜索 `winget` 官方软件源：
     ```powershell
     winget install Microsoft.devtunnel --source winget
     ```
  2. 若网络仍不通畅，最稳妥的备选方案是通过代理直接从微软官方下载单文件 `devtunnel.exe`，放到仓库根目录或系统 `PATH` 中，零依赖即开即用。

---

### 2. 代理环境下的隧道登录与建连
- **现象**：本机开启了代理软件，但命令行直接运行 `devtunnel user login` 或 `devtunnel host` 时报网络不可达，或者本地端口转发时把 `127.0.0.1` 流量也送进了代理导致环回失败。
- **根因**：`devtunnel` CLI 依赖系统环境变量 `HTTP_PROXY` / `HTTPS_PROXY` 穿透外网控制面，但若未配置 `NO_PROXY`，回源访问本地 `127.0.0.1:8765` 时也可能被代理截胡。
- **解法**：
  1. 在启动 `devtunnel` 之前精确注入：
     ```powershell
     $env:HTTP_PROXY  = $ProxyUrl
     $env:HTTPS_PROXY = $ProxyUrl
     $env:NO_PROXY    = "localhost,127.0.0.1"
     ```
  2. 创建持久化且允许匿名穿透（由 MCP 路径高熵密钥负责鉴权）的隧道，并显式声明 HTTP 协议：
     ```powershell
     devtunnel create agy-mcp --allow-anonymous
     devtunnel port create agy-mcp -p 8765 --protocol http
     ```
  3. 注意环境隔离：**本地 FastMCP 服务监听 `127.0.0.1` 时要清除 `HTTP_PROXY`/`HTTPS_PROXY`**，仅在拉起子进程 `agy.exe`（需要访问云端模型 API）和 `devtunnel` 时按需注入代理。

---

### 3. `421 Misdirected Request` 拦截
- **现象**：本地 `curl http://127.0.0.1:8765/mcp/...` 一切正常，但通过 Dev Tunnel 公网域名访问时，MCP 服务端直接返回 `421 Misdirected Request`。
- **根因**：新版 `mcp` SDK（FastMCP）默认开启了 **DNS Rebinding Protection**，只允许 `Host` 头为 `localhost` 或 `127.0.0.1` 的请求。而经过 Dev Tunnel 转发后，请求的 `Host` 头变为 `*.devtunnels.ms`，从而被安全中间件直接拒绝。
- **解法**：
  在初始化 `FastMCP` 时显式关闭 DNS Rebinding Host 校验，同时将公网端点挂载在 **32 位高熵随机路径** `/mcp/<MCP_SECRET_PATH>` 下，兼顾连通性与访问控制：
  ```python
  from mcp.server.transport_security import TransportSecuritySettings

  mcp = FastMCP(
      name="agy-hydrogen-bridge",
      host=HOST,
      port=PORT,
      streamable_http_path=f"/mcp/{MCP_SECRET_PATH}",
      stateless_http=True,
      json_response=True,
      transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
  )
  ```

---

### 4. 无头模式写文件被取消 & 空响应误报 `completed`
- **现象**：从云端派发“创建 `hello.py` 并运行”的简单任务，Hydrogen 很快结束，Bridge 返回 `status="completed"`，但工作区里**根本没有生成文件**，且 `response` 字段为空。
- **根因（双重 Bug 叠加）**：
  1. 本地以无头模式调用 `agy.exe -p ...` 时，若未开启 `skip_permissions`，Hydrogen 尝试调用 `write_file` 会触发交互审批；由于无头模式没有 UI 弹窗供人工确认，工具执行直接被取消（`Tool execution was canceled`）。
  2. 旧版 Bridge 仅判断 `parsed.get("status") == "SUCCESS" and proc.returncode == 0` 就标记为 `completed`，忽略了 `response` 为空的异常情况。
- **解法**：
  1. 在本地配置中为受控工作区项目开启 `skip_permissions=True`（即附加 `--dangerously-skip-permissions`），**同时刻意不将该开关暴露为云端 MCP 参数**，防止云端提示词注入导致未授权提权。
  2. 在 Bridge 结果解析层增加**空响应拦截**：当 `status == "SUCCESS"` 但 `response` 去除空白后为空时，强制判定为 `status = "failed"` 并写入明确的错误告警，提示检查 `skip_permissions` 与 `stderr_tail`。

---

### 5. `DEADLINE_EXCEEDED` (20s 超时) 排查与根治
- **现象**：Gemini Web 调用 MCP 工具时频繁报 `DEADLINE_EXCEEDED`，提示超过约 20 秒无响应，有时甚至连轻量的 `list_projects` 也超时。
- **根因**：
  1. **Windows 控制台快速编辑模式（QuickEdit Mode）**：在 PowerShell / CMD 窗口中，只要鼠标不小心左键点中窗口（进入文字选中状态），整个控制台的标准输出流会被 Windows 挂起，连带阻塞 Python / `devtunnel` 进程假死。
  2. **同步长任务阻塞**：Gemini 云端对单次 MCP HTTP 请求的超时容忍约为 20 秒，若在工具内同步等待编码任务完成必然超时。
  3. **有状态 SSE/Session 断连重连问题**：公网隧道长连接抖动时，有状态 MCP 会话容易失效。
- **解法**：
  1. **Win32 API 自动禁用快速编辑模式**：在 `start_bridge.ps1` 启动最顶部调用 `kernel32.dll` 的 `GetStdHandle` / `GetConsoleMode` / `SetConsoleMode`，清除 `ENABLE_QUICK_EDIT_MODE` (`0x0040`) 并保留扩展标志 (`0x0080`)，彻底免疫鼠标误点卡死。
  2. **全异步 + 短轮询**：`submit_hydrogen_task` 立即返回 `job_id`；`get_task_result` 默认 `wait_seconds=15`（服务端硬限 `<=25` 秒），确保每次请求在云端超时阈值前稳定返回。
  3. **开启 `stateless_http=True` + `json_response=True`**：消除长连接 Session 漂移问题。
  4. **双端 `curl.exe` 自检**：启动脚本在本地端口就绪后，自动通过 `curl.exe` 向 `$PublicUrl` 发送 `POST {}` 验证公网链路（返回 `400` 或 `200` 即说明 Dev Tunnel -> FastMCP 全程畅通）。

---

### 6. PowerShell 嵌套 Here-String 截断坑
- **现象**：早期通过自动化命令或脚本动态生成 `start_bridge.ps1` 时，若脚本内包含嵌套的 Here-String（如 `@' ... '@` 中又写了内层 `@' ... '@`），会导致内层终止符提前截断外层字符串，余下的脚本片段被直接当成命令行执行并报错。
- **解法**：
  1. 需要内嵌 C# P/Invoke 代码（如禁用快速编辑模式）时，改用单行转义字符串，避免嵌套 Here-String；
  2. 任何脚本生成或修改后，强制使用 PowerShell 官方语法解析器校验零语法错误：
     ```powershell
     $errors = $null
     [System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$null, [ref]$errors)
     # 必须确保 $errors.Count -eq 0
     ```

---

### 7. 系统默认 Python 3.7 陷阱
- **现象**：直接调用系统 `python` 启动 Bridge 或让 Hydrogen 在任务中直接执行 `python ...` 时，出现 `TypeError: unsupported operand type(s) for |: 'type' and 'NoneType'`（Python 3.10 联合类型语法）或找不到 `mcp` 包。
- **根因**：本机系统 `PATH` 中的默认 `python` 指向老旧的 Anaconda `base` 环境（Python 3.7），而 `mcp` SDK 与现代类型注解均要求 Python 3.10+。
- **解法**：
  1. 在 `config/bridge.config.ps1` 中通过 `$PythonExe` 显式锁定独立的 Python 3.10+ 解释器路径；
  2. 在 `skills/agy-hydrogen-workflow/SKILL.md` 中明确要求：派发给 Hydrogen 的任务若涉及运行 Python 脚本或测试，必须在 Prompt 中显式指定 Python 3.10+ 解释器路径，禁止依赖裸 `python` 命令。

---

### 8. 从 3 个弹窗重构为 1 个干净主控台
- **现象**：初代启动脚本会弹出 3 个命令行窗口（主控窗 + MCP 窗 + DevTunnel 窗），桌面杂乱、日志分散，且关掉其中一个窗口后其他后台进程容易变成孤儿进程残留占用 8765 端口。
- **解法**：重构为统一的单窗口生命周期控制器（`scripts/start_bridge.ps1`）：
  1. 启动前自动清理 8765 端口占用与残留 `devtunnel` 进程；
  2. 使用 `Start-Process -WindowStyle Hidden` 静默在后台拉起 MCP 与 DevTunnel，并将标准输出/错误重定向至 `logs/` 下 4 个独立文件（`mcp.out.log`、`mcp.err.log`、`tunnel.out.log`、`tunnel.err.log`）；
  3. 针对 PowerShell 5.1 默认读取容易锁文件的问题，手写基于 `System.IO.FileStream(..., FileShare.ReadWrite)` + `UTF8.GetDecoder()` 字节流增量读取器，在单一主控台实时着色合并打印 `[MCP]` 与 `[TUNNEL]`；
  4. 循环中实时检测 `HasExited`，任一后台进程意外崩溃立即刷出残余日志并红色告警；
  5. `finally` 块配合键盘轮询，按 `Q` 或 `Ctrl+C`（或关闭主窗前清理）通过 `taskkill /PID ... /T /F` 一键彻底停止全部子进程树。

---

### 9. Gemini Gem 升级为 Skill 及 Chat / Task 双模式验证
- **演进**：最初将协作指令写在单个 Gemini Gem 中，切换新对话或使用通用对话模式时无法自动继承协作规范；将其整理为标准 `SKILL.md` 后，实现了跨对话、跨任务的稳定自动触发。
- **实测对比与注意项**：
  - **Chat 模式**：适合日常交互式开发。Neon 能严格遵守「建项目 -> 派发 Hydrogen -> 轮询结果 -> 只读验收 -> 必要时带 `conversation_id` 返工」闭环，每一步可控性强。
  - **Task 模式（无人值守长任务）**：实测可用于较耗时的端到端编码与验证任务，但需注意两点：
    1. 提前在客户端将 MCP 工具调用设置为「始终允许（Always Allow）」，避免 Task 在后台等待人工授权而停滞；
    2. 长时间运行期间必须关闭本地 Windows 自动睡眠/休眠，保证 MCP 与 Dev Tunnel 持续在线。
