# ======================== AGY Hydrogen Bridge 个人配置模板 ========================
# 使用前请复制本文件为同目录下的 config/bridge.config.ps1，并替换为您的真实配置：
#   Copy-Item config\bridge.config.example.ps1 config\bridge.config.ps1
# 注意：config/bridge.config.ps1 已被 .gitignore 忽略，切勿提交个人密钥到 Git 仓库！

# 1. Python 3.10+ 解释器路径（建议使用独立的 Conda 或 venv 环境，切勿使用旧版 Python 3.7）
$PythonExe = "C:\Path\To\Python310\python.exe"

# 2. 高熵随机路径密钥（用于保护公网 MCP 端点 URL，建议至少 32 位随机字符）
#    可在 PowerShell 中运行以下命令生成：
#    -join ((48..57 + 65..90 + 97..122) | Get-Random -Count 32 | ForEach-Object {[char]$_})
$SecretPath = "REPLACE_WITH_32_CHAR_RANDOM_SECRET"

# 3. 本地 HTTP 代理地址（若国内网络环境需要代理访问 Gemini / Dev Tunnels，填写如 http://127.0.0.1:7890；直连请留空 ""）
$ProxyUrl = "http://127.0.0.1:7890"

# 4. Microsoft Dev Tunnels 隧道名称与本地 MCP 监听端口
$TunnelName = "agy-mcp"
$Port       = 8765

# 5. Dev Tunnel 分配的公网访问地址（创建隧道后运行 `devtunnel show <TunnelName>` 查看并替换域名）
$PublicUrl = "https://REPLACE_WITH_TUNNEL_ID-8765.REGION.devtunnels.ms/mcp/$SecretPath"

# 6. 工作区总目录（create_project 新建的项目均限定在该目录下一级，也会自动发现该目录中的已有子项目）
$WorkspaceRoot = "$env:USERPROFILE\agy-workspace"

# 7. 项目登记表路径（默认使用 config/projects.json，可从 config/projects.example.json 复制创建）
$ProjectsConfig = Join-Path (Split-Path -Parent $PSScriptRoot) "config\projects.json"

# 8. 无头模式默认是否跳过本地审批（$true = 附加 --dangerously-skip-permissions，允许直接写文件与跑命令）
$DefaultSkipPermissions = $true
