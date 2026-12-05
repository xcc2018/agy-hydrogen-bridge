import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return default


def _resolve_agy_exe() -> str:
    override = os.environ.get("AGY_EXE", "").strip()
    if override:
        return override
    found = shutil.which("agy")
    if found:
        return found
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return str(Path(local_app_data) / "agy" / "bin" / "agy.exe")
    return str(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")


# ======================== 基础配置区 ========================
# 代理地址（可选；无代理需求时留空即可）
PROXY_URL = os.environ.get("AGY_PROXY_URL", "").strip()
AGY_EXE = _resolve_agy_exe()

# 新建项目的统一工作区总目录（所有 create_project 创建的项目都严格限定在此目录下）
WORKSPACE_ROOT = Path(
    os.environ.get("AGY_WORKSPACE_ROOT", "").strip() or (Path.home() / "agy-workspace")
).expanduser().resolve()

# 项目元信息配置文件（用于保存项目描述/模型偏好，及登记工作区以外的已有项目）
_BASE_DIR = Path(__file__).resolve().parent
_DEFAULT_PROJECTS_CONFIG = _BASE_DIR / "config" / "projects.json"
if not _DEFAULT_PROJECTS_CONFIG.exists() and (_BASE_DIR / "projects.json").exists():
    _DEFAULT_PROJECTS_CONFIG = _BASE_DIR / "projects.json"

PROJECTS_CONFIG_FILE = Path(
    os.environ.get("AGY_PROJECTS_CONFIG", "").strip()
    or os.environ.get("AGY_PROJECTS_FILE", "").strip()
    or _DEFAULT_PROJECTS_CONFIG
).expanduser().resolve()

# 全局默认执行模型与允许切换的 Hydrogen 模型列表
DEFAULT_MODEL = os.environ.get("AGY_DEFAULT_MODEL", "gemini-4-hydrogen-high").strip() or "gemini-4-hydrogen-high"
ALLOWED_MODELS = {
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-xhigh",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
}

# 工作区下新建/自动发现项目的默认权限策略：
# False = 遵循 Antigravity 自身的 permissions 规则（更安全）
# True  = 附加 --dangerously-skip-permissions（无头模式需要直接写文件或执行命令时使用；刻意不暴露为云端 MCP 参数）
WORKSPACE_DEFAULT_SKIP_PERMISSIONS = _env_bool("AGY_DEFAULT_SKIP_PERMISSIONS", True)

# 监听地址、端口与高熵路径密钥（强烈建议通过环境变量 MCP_SECRET_PATH 固定）
HOST = os.environ.get("AGY_BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT = int(os.environ.get("AGY_BRIDGE_PORT") or os.environ.get("MCP_PORT") or "8765")
MCP_SECRET_PATH = os.environ.get("MCP_SECRET_PATH", "").strip() or secrets.token_urlsafe(24)
# ============================================================

PROJECT_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


@dataclass
class ProjectConfig:
    name: str
    root: Path
    description: str = ""
    default_model: str = DEFAULT_MODEL
    skip_permissions: bool = WORKSPACE_DEFAULT_SKIP_PERMISSIONS
    managed_in_workspace: bool = False


@dataclass
class JobState:
    job_id: str
    project: str
    workdir: str
    model: str
    prompt: str
    skip_permissions: bool = False
    status: str = "running"  # running | completed | failed | cancelled
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    conversation_id: str = ""
    response: str = ""
    error: str = ""
    stderr_tail: str = ""
    usage: dict = field(default_factory=dict)
    returncode: int | None = None
    proc: subprocess.Popen | None = field(default=None, repr=False)


JOBS: dict[str, JobState] = {}
JOBS_LOCK = threading.Lock()
CONFIG_LOCK = threading.Lock()


def _is_within(target: Path, root: Path) -> bool:
    return target == root or root in target.parents


def _validate_project_name(name: str) -> str:
    clean = name.strip()
    if not PROJECT_NAME_RE.match(clean):
        raise ValueError(
            "项目名格式不合法：仅允许以字母或数字开头，包含英文字母、数字、短横线(-)或下划线(_)，长度 1~64。"
        )
    if clean.upper() in WINDOWS_RESERVED_NAMES:
        raise ValueError(f"项目名 '{clean}' 为 Windows 系统保留名称，请换一个名称。")
    return clean


def _read_config_raw() -> dict:
    if not PROJECTS_CONFIG_FILE.exists():
        return {"projects": {}}
    try:
        data = json.loads(PROJECTS_CONFIG_FILE.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return {"projects": {}}
        if not isinstance(data.get("projects"), dict):
            data["projects"] = {}
        return data
    except Exception as exc:
        raise ValueError(f"读取项目配置文件失败 ({PROJECTS_CONFIG_FILE})：{exc}") from exc


def _write_config_raw(data: dict) -> None:
    PROJECTS_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROJECTS_CONFIG_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _load_projects() -> dict[str, ProjectConfig]:
    """合并读取项目配置文件与 WORKSPACE_ROOT 下的子目录，支持热加载。"""
    with CONFIG_LOCK:
        raw = _read_config_raw()

    projects: dict[str, ProjectConfig] = {}
    registered_roots: set[Path] = set()

    for name, cfg in raw.get("projects", {}).items():
        if not isinstance(cfg, dict) or not cfg.get("path"):
            continue
        model = cfg.get("default_model") or DEFAULT_MODEL
        if model not in ALLOWED_MODELS:
            model = DEFAULT_MODEL
        root = Path(cfg["path"]).expanduser().resolve()
        projects[name] = ProjectConfig(
            name=name,
            root=root,
            description=str(cfg.get("description", "")),
            default_model=model,
            skip_permissions=bool(cfg.get("skip_permissions", WORKSPACE_DEFAULT_SKIP_PERMISSIONS)),
            managed_in_workspace=_is_within(root, WORKSPACE_ROOT),
        )
        registered_roots.add(root)

    # 自动发现工作区总目录下手动建立或尚未登记的一级子目录
    if WORKSPACE_ROOT.is_dir():
        for child in sorted(WORKSPACE_ROOT.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            resolved = child.resolve()
            if child.name in projects or resolved in registered_roots:
                continue
            projects[child.name] = ProjectConfig(
                name=child.name,
                root=resolved,
                description="(在工作区自动发现的项目目录)",
                default_model=DEFAULT_MODEL,
                skip_permissions=WORKSPACE_DEFAULT_SKIP_PERMISSIONS,
                managed_in_workspace=True,
            )

    return projects


def _resolve_project_workdir(project: str, subdir: str = "") -> tuple[ProjectConfig, Path]:
    """支持传入项目名或已注册/工作区项目内的绝对路径，并防止越界。"""
    projects = _load_projects()
    key = project.strip()

    if key in projects:
        proj = projects[key]
        base = proj.root
    else:
        candidate = Path(key).expanduser().resolve()
        matched = [p for p in projects.values() if _is_within(candidate, p.root)]
        if not matched:
            available = ", ".join(sorted(projects.keys())) or "(当前暂无项目，可先调用 create_project 创建)"
            raise ValueError(
                f"未找到项目 '{project}'。当前可用项目：{available}"
            )
        proj = max(matched, key=lambda p: len(p.root.parts))
        base = candidate

    target = (base / subdir).resolve() if subdir.strip() else base
    if not _is_within(target, proj.root):
        raise ValueError(f"目标路径越界：{target} 不在项目 '{proj.name}' 根目录 {proj.root} 内。")
    if not target.is_dir():
        raise ValueError(f"目标目录不存在：{target}")

    return proj, target


def _build_agy_env() -> dict[str, str]:
    env = os.environ.copy()
    if PROXY_URL:
        env["HTTP_PROXY"] = PROXY_URL
        env["HTTPS_PROXY"] = PROXY_URL
        env["NO_PROXY"] = "localhost,127.0.0.1"
    return env


def _run_job_thread(job: JobState, resume_conversation_id: str) -> None:
    cmd = [
        AGY_EXE,
        "-p",
        job.prompt,
        "--model",
        job.model,
        "--output-format",
        "json",
    ]
    if resume_conversation_id:
        cmd.extend(["--conversation", resume_conversation_id])
    if job.skip_permissions:
        cmd.append("--dangerously-skip-permissions")

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=job.workdir,
            env=_build_agy_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        with JOBS_LOCK:
            job.proc = proc

        stdout, stderr = proc.communicate()
        with JOBS_LOCK:
            if job.status == "cancelled":
                job.finished_at = time.time()
                return
            job.returncode = proc.returncode
            job.stderr_tail = (stderr or "")[-2000:]
            job.finished_at = time.time()

            parsed = None
            for line in reversed((stdout or "").splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        parsed = json.loads(line)
                        break
                    except json.JSONDecodeError:
                        pass

            if parsed:
                job.conversation_id = parsed.get("conversation_id", "")
                job.response = parsed.get("response", "")
                job.usage = parsed.get("usage", {}) or {}
                if parsed.get("status") == "SUCCESS" and proc.returncode == 0:
                    if not (job.response or "").strip():
                        job.status = "failed"
                        job.error = (
                            "Hydrogen 返回 SUCCESS 但 response 为空（通常由无头模式下工具权限被取消或内部异常导致），"
                            "请检查本地 skip_permissions 配置或 stderr_tail。"
                        )
                    else:
                        job.status = "completed"
                else:
                    job.status = "failed"
                    job.error = parsed.get("error") or f"status={parsed.get('status')}, exit={proc.returncode}"
            else:
                if proc.returncode == 0:
                    raw_out = (stdout or "").strip()
                    if not raw_out:
                        job.status = "failed"
                        job.error = "Hydrogen 退出码为 0 但 stdout 与 response 均为空，请检查 stderr_tail。"
                    else:
                        job.status = "completed"
                        job.response = raw_out
                else:
                    job.status = "failed"
                    job.error = f"agy 退出码 {proc.returncode}，未返回合法 JSON"
                    job.response = (stdout or "")[-2000:]
    except Exception as exc:
        with JOBS_LOCK:
            job.status = "failed"
            job.error = f"启动 agy 失败: {exc}"
            job.finished_at = time.time()


mcp = FastMCP(
    name="agy-hydrogen-bridge",
    instructions=(
        "你负责架构规划、任务拆解与最终验收；本地代码编写与命令执行统一委派给后端的 Antigravity Hydrogen 代理。"
        f"工作区总目录位于 {WORKSPACE_ROOT}。"
        "标准工作流："
        "1) 当用户要求新建项目时，先调用 create_project(name=..., description=...) 在工作区下建立专属英文短横线命名目录；"
        "2) 操作已有项目前可调用 list_projects 查看项目列表，并用 inspect_workspace 了解现状；"
        "3) 拟定明确实施方案后调用 submit_hydrogen_task(project=..., prompt=...) 异步派发给 Hydrogen；"
        "4) 调用 get_task_result 轮询等待完成；"
        "5) 用 inspect_workspace 的 git_status / git_diff / read_file 验收，如需修改可传入返回的 conversation_id 续接返工。"
    ),
    host=HOST,
    port=PORT,
    streamable_http_path=f"/mcp/{MCP_SECRET_PATH}",
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def list_projects() -> dict:
    """列出工作区总目录（由 AGY_WORKSPACE_ROOT 配置）及已注册的所有项目。"""
    projects = _load_projects()
    return {
        "workspace_root": str(WORKSPACE_ROOT),
        "projects": [
            {
                "project": p.name,
                "path": str(p.root),
                "exists": p.root.is_dir(),
                "description": p.description,
                "default_model": p.default_model,
                "skip_permissions": p.skip_permissions,
            }
            for p in projects.values()
        ],
    }


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )
)
def create_project(
    name: str,
    description: str = "",
    default_model: str = DEFAULT_MODEL,
    init_git: bool = True,
) -> dict:
    """在工作区总目录下创建新的项目文件夹并自动注册。项目名应使用简洁的英文、数字与短横线（如 my-new-app）。"""
    clean_name = _validate_project_name(name)
    selected_model = default_model.strip() or DEFAULT_MODEL
    if selected_model not in ALLOWED_MODELS:
        raise ValueError(f"不支持的模型 {selected_model}，可选：{sorted(ALLOWED_MODELS)}")

    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    proj_dir = (WORKSPACE_ROOT / clean_name).resolve()
    if proj_dir.parent != WORKSPACE_ROOT:
        raise ValueError("非法项目路径，仅允许在工作区总目录下一级创建项目。")

    with CONFIG_LOCK:
        raw = _read_config_raw()
        if clean_name in raw["projects"] or proj_dir.exists():
            raise ValueError(f"项目或目录已存在：{proj_dir}。如需继续开发请直接使用 project='{clean_name}'。")

        proj_dir.mkdir(parents=False, exist_ok=False)

        git_status_msg = "skipped"
        if init_git:
            try:
                res = subprocess.run(
                    ["git", "init"],
                    cwd=str(proj_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                git_status_msg = "initialized" if res.returncode == 0 else f"failed: {res.stderr.strip()}"
            except FileNotFoundError:
                git_status_msg = "git_not_installed"

        raw["projects"][clean_name] = {
            "path": proj_dir.as_posix(),
            "description": description.strip(),
            "default_model": selected_model,
            "skip_permissions": WORKSPACE_DEFAULT_SKIP_PERMISSIONS,
        }
        _write_config_raw(raw)

    return {
        "project": clean_name,
        "path": str(proj_dir),
        "description": description.strip(),
        "default_model": selected_model,
        "skip_permissions": WORKSPACE_DEFAULT_SKIP_PERMISSIONS,
        "git": git_status_msg,
        "message": f"项目目录已创建并注册，接下来可直接对 project='{clean_name}' 调用 submit_hydrogen_task。",
    }


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def inspect_workspace(
    project: str,
    mode: Literal["tree", "git_status", "git_diff", "read_file"] = "tree",
    relative_file_path: str = "",
    subdir: str = "",
    max_chars: int = 12000,
) -> str:
    """只读查看指定项目的目录树、Git 变更或源码文件。"""
    proj, base = _resolve_project_workdir(project, subdir)

    if mode == "tree":
        lines = [f"Project: {proj.name} ({base})"]
        ignore = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
        count = 0
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in ignore)
            rel_root = Path(root).relative_to(base)
            depth = len(rel_root.parts)
            if depth > 3:
                dirs[:] = []
                continue
            indent = "  " * depth
            if depth > 0:
                lines.append(f"{indent}{rel_root.name}/")
            for f in sorted(files):
                lines.append(f"{indent}  {f}")
                count += 1
                if count >= 200:
                    lines.append("... (文件超过 200 个，已截断)")
                    return "\n".join(lines)[:max_chars]
        return "\n".join(lines)[:max_chars]

    if mode == "read_file":
        if not relative_file_path:
            raise ValueError("mode='read_file' 时必须提供 relative_file_path")
        file_path = (base / relative_file_path).resolve()
        if not _is_within(file_path, proj.root):
            raise ValueError(f"文件路径越界：{file_path} 不在项目 '{proj.name}' 根目录内。")
        if not file_path.is_file():
            raise ValueError(f"文件不存在：{file_path}")
        content = file_path.read_text(encoding="utf-8", errors="replace")
        if len(content) > max_chars:
            return content[:max_chars] + f"\n\n... (已截断，总长度 {len(content)} 字符)"
        return content

    git_cmd = ["git", "status", "--short"] if mode == "git_status" else ["git", "diff"]
    res = subprocess.run(
        git_cmd,
        cwd=str(base),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    output = (res.stdout or res.stderr or "(无输出)").strip()
    if len(output) > max_chars:
        return output[:max_chars] + f"\n\n... (已截断，总长度 {len(output)} 字符)"
    return output


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    )
)
def submit_hydrogen_task(
    prompt: str,
    project: str,
    subdir: str = "",
    model: str = "",
    conversation_id: str = "",
) -> dict:
    """向指定项目目录异步派发一个由本地 Hydrogen 执行的任务，立即返回 job_id。"""
    proj, workdir = _resolve_project_workdir(project, subdir)
    selected_model = model.strip() or proj.default_model
    if selected_model not in ALLOWED_MODELS:
        raise ValueError(f"不支持的模型 {selected_model}，可选：{sorted(ALLOWED_MODELS)}")
    if not Path(AGY_EXE).is_file():
        raise FileNotFoundError(f"未找到 agy.exe：{AGY_EXE}")

    job_id = uuid.uuid4().hex[:10]
    job = JobState(
        job_id=job_id,
        project=proj.name,
        workdir=str(workdir),
        model=selected_model,
        prompt=prompt,
        skip_permissions=proj.skip_permissions,
    )
    with JOBS_LOCK:
        JOBS[job_id] = job

    t = threading.Thread(target=_run_job_thread, args=(job, conversation_id.strip()), daemon=True)
    t.start()

    return {
        "job_id": job_id,
        "status": "running",
        "project": proj.name,
        "workdir": str(workdir),
        "model": selected_model,
        "skip_permissions": proj.skip_permissions,
        "message": "任务已派发给本地 Hydrogen，请调用 get_task_result 查询结果。",
    }


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def get_task_result(job_id: str, wait_seconds: int = 15) -> dict:
    """查询 Hydrogen 异步任务的状态与结果。可最多等待 wait_seconds 秒以减少轮询次数。"""
    wait_seconds = max(0, min(wait_seconds, 25))
    deadline = time.time() + wait_seconds

    while True:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job:
                raise ValueError(f"未找到任务 job_id={job_id}")
            if job.status != "running" or time.time() >= deadline:
                elapsed = round((job.finished_at or time.time()) - job.started_at, 2)
                return {
                    "job_id": job.job_id,
                    "project": job.project,
                    "workdir": job.workdir,
                    "status": job.status,
                    "model": job.model,
                    "elapsed_seconds": elapsed,
                    "conversation_id": job.conversation_id,
                    "response": job.response[-12000:],
                    "error": job.error,
                    "stderr_tail": job.stderr_tail if job.status == "failed" else "",
                    "usage": job.usage,
                }
        time.sleep(1.0)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def cancel_task(job_id: str) -> dict:
    """强制终止正在运行的本地 Hydrogen 任务。"""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise ValueError(f"未找到任务 job_id={job_id}")
        if job.status != "running":
            return {"job_id": job_id, "status": job.status, "message": "任务已结束，无需取消。"}
        job.status = "cancelled"
        if job.proc and job.proc.poll() is None:
            job.proc.terminate()
    return {"job_id": job_id, "status": "cancelled", "message": "已发送终止信号。"}


if __name__ == "__main__":
    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    loaded = _load_projects()
    print("=" * 64)
    print(f"MCP 本地地址 : http://{HOST}:{PORT}/mcp/{MCP_SECRET_PATH}")
    print(f"工作区总目录 : {WORKSPACE_ROOT}")
    print(f"项目配置文件 : {PROJECTS_CONFIG_FILE}")
    print(f"新项目免审批 : {WORKSPACE_DEFAULT_SKIP_PERMISSIONS}")
    print(f"已加载项目数 : {len(loaded)}")
    for p in loaded.values():
        flag = "OK" if p.root.is_dir() else "目录不存在!"
        print(f"  - {p.name:<18} -> {p.root} [{flag}]")
    print("=" * 64)
    mcp.run(transport="streamable-http")
