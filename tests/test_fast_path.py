import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agy_bridge_mcp as bridge


class FastPathTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name).resolve()
        self.workspace_root = self.tmp_root / "workspace"
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.config_file = self.tmp_root / "config" / "projects.json"
        self.config_file.parent.mkdir(parents=True, exist_ok=True)

        self.proj_ro_dir = self.workspace_root / "demo-ro"
        self.proj_rw_dir = self.workspace_root / "demo-rw"
        self.proj_ro_dir.mkdir(parents=True, exist_ok=True)
        self.proj_rw_dir.mkdir(parents=True, exist_ok=True)

        self._write_projects(
            {
                "projects": {
                    "demo-ro": {
                        "path": self.proj_ro_dir.as_posix(),
                        "description": "legacy project without fast-path flags",
                    },
                    "demo-rw": {
                        "path": self.proj_rw_dir.as_posix(),
                        "description": "fast-path enabled project",
                        "allow_fast_write": True,
                        "allow_fast_exec": True,
                        "fast_exec_allowlist": ["git", "pytest", "ruff", "gh", "python"],
                    },
                }
            }
        )

        self._patchers = [
            mock.patch.object(bridge, "WORKSPACE_ROOT", self.workspace_root),
            mock.patch.object(bridge, "PROJECTS_CONFIG_FILE", self.config_file),
            mock.patch.object(bridge, "FAST_PYTHON_EXE", sys.executable),
        ]
        for patcher in self._patchers:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self._patchers):
            patcher.stop()
        self._tmp.cleanup()

    def _write_projects(self, data: dict) -> None:
        self.config_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------- 向下兼容与项目配置 ----------------

    def test_backward_compatible_load_and_create_project(self) -> None:
        loaded = bridge._load_projects()
        self.assertIn("demo-ro", loaded)
        ro = loaded["demo-ro"]
        self.assertFalse(ro.allow_fast_write)
        self.assertFalse(ro.allow_fast_exec)
        self.assertEqual(ro.fast_exec_allowlist, bridge.DEFAULT_FAST_EXEC_ALLOWLIST)

        rw = loaded["demo-rw"]
        self.assertTrue(rw.allow_fast_write)
        self.assertTrue(rw.allow_fast_exec)

        listed = bridge.list_projects()
        by_name = {item["project"]: item for item in listed["projects"]}
        self.assertFalse(by_name["demo-ro"]["allow_fast_write"])
        self.assertFalse(by_name["demo-ro"]["allow_fast_exec"])
        self.assertTrue(by_name["demo-rw"]["allow_fast_write"])
        self.assertTrue(by_name["demo-rw"]["allow_fast_exec"])

        created = bridge.create_project(name="brand-new-app", description="test", init_git=False)
        self.assertEqual(created["default_model"], "gemini-helium-high")
        self.assertFalse(created["allow_fast_write"])
        self.assertFalse(created["allow_fast_exec"])
        self.assertEqual(created["fast_exec_allowlist"], bridge.DEFAULT_FAST_EXEC_ALLOWLIST)

        persisted = json.loads(self.config_file.read_text(encoding="utf-8"))
        self.assertEqual(persisted["projects"]["brand-new-app"]["default_model"], "gemini-helium-high")

    def test_default_model_and_allowed_models(self) -> None:
        self.assertEqual(bridge.DEFAULT_MODEL, "gemini-helium-high")
        expected_helium = {
            "gemini-helium-high",
            "gemini-helium-xhigh",
            "gemini-helium-medium",
            "gemini-helium-low",
        }
        expected_hydrogen = {
            "gemini-4-hydrogen-high",
            "gemini-4-hydrogen-xhigh",
            "gemini-4-hydrogen-medium",
            "gemini-4-hydrogen-low",
        }
        self.assertTrue(expected_helium.issubset(bridge.ALLOWED_MODELS))
        self.assertTrue(expected_hydrogen.issubset(bridge.ALLOWED_MODELS))

    # ---------------- search_workspace ----------------

    def test_search_workspace_plain_regex_glob_skip_and_truncate(self) -> None:
        (self.proj_rw_dir / "src").mkdir(parents=True, exist_ok=True)
        (self.proj_rw_dir / ".git").mkdir(parents=True, exist_ok=True)
        (self.proj_rw_dir / "src" / "app.py").write_text(
            "def greet_user():\n    return 'hello token_alpha'\n",
            encoding="utf-8",
        )
        (self.proj_rw_dir / "notes.md").write_text(
            "token_alpha in markdown\nline_2\n",
            encoding="utf-8",
        )
        (self.proj_rw_dir / ".git" / "config").write_text(
            "token_alpha inside git must be skipped\n",
            encoding="utf-8",
        )
        (self.proj_rw_dir / "binary.bin").write_bytes(b"token_alpha\x00binary_payload")
        (self.proj_rw_dir / "huge.txt").write_bytes(b"token_alpha\n" * 60000)

        # 普通文本搜索（自动跳过 .git / 二进制 / >512KB）
        res_plain = bridge.search_workspace(project="demo-rw", query="token_alpha")
        self.assertEqual(res_plain["count"], 2)
        self.assertFalse(res_plain["truncated"])
        files_found = {m["file"] for m in res_plain["matches"]}
        self.assertEqual(files_found, {"src/app.py", "notes.md"})

        # 正则搜索 + 文件名 glob
        res_regex = bridge.search_workspace(
            project="demo-rw",
            query=r"def\s+greet_\w+",
            glob="*.py",
            is_regex=True,
        )
        self.assertEqual(res_regex["count"], 1)
        self.assertEqual(res_regex["matches"][0]["file"], "src/app.py")

        # 含路径分隔符的 POSIX 相对路径 glob
        res_path_glob = bridge.search_workspace(
            project="demo-rw",
            query="token_alpha",
            glob="src/*.py",
        )
        self.assertEqual(res_path_glob["count"], 1)
        self.assertEqual(res_path_glob["matches"][0]["file"], "src/app.py")

        # max_results 截断验证
        (self.proj_rw_dir / "multi.txt").write_text(
            "\n".join(f"hit_item_{i}" for i in range(10)),
            encoding="utf-8",
        )
        res_trunc = bridge.search_workspace(project="demo-rw", query="hit_item_", max_results=3)
        self.assertEqual(res_trunc["count"], 3)
        self.assertTrue(res_trunc["truncated"])

    # ---------------- edit_workspace_file ----------------

    def test_edit_workspace_file_guards_and_modes(self) -> None:
        # 1. allow_fast_write=False 默认拦截
        denied = bridge.edit_workspace_file(
            project="demo-ro",
            path="a.txt",
            mode="write",
            content="hello",
        )
        self.assertFalse(denied["ok"])
        self.assertIn("allow_fast_write", denied["error"])

        # 2. ../ 路径穿越拦截
        escape_res = bridge.edit_workspace_file(
            project="demo-rw",
            path="../escape.txt",
            mode="write",
            content="bad",
        )
        self.assertFalse(escape_res["ok"])
        self.assertIn("越界", escape_res["error"])

        # 3. .git 与 .env 拦截，.env.example 允许
        (self.proj_rw_dir / ".git").mkdir(parents=True, exist_ok=True)
        git_res = bridge.edit_workspace_file(
            project="demo-rw",
            path=".git/hooks/pre-commit",
            mode="write",
            content="echo bad",
        )
        self.assertFalse(git_res["ok"])

        env_res = bridge.edit_workspace_file(
            project="demo-rw",
            path=".env",
            mode="write",
            content="SECRET=123",
        )
        self.assertFalse(env_res["ok"])

        env_local_res = bridge.edit_workspace_file(
            project="demo-rw",
            path=".env.local",
            mode="write",
            content="SECRET=123",
        )
        self.assertFalse(env_local_res["ok"])

        env_example_res = bridge.edit_workspace_file(
            project="demo-rw",
            path=".env.example",
            mode="write",
            content="SECRET=changeme\n",
        )
        self.assertTrue(env_example_res["ok"])
        self.assertTrue(env_example_res["created"])

        # 4. write 超过 100KB 拦截
        oversized = "x" * (bridge.MAX_FAST_WRITE_BYTES + 1)
        big_res = bridge.edit_workspace_file(
            project="demo-rw",
            path="big.txt",
            mode="write",
            content=oversized,
        )
        self.assertFalse(big_res["ok"])

        # 5. write 新建 + 覆盖
        write_new = bridge.edit_workspace_file(
            project="demo-rw",
            path="pkg/mod.py",
            mode="write",
            content="VALUE = 1\n",
        )
        self.assertTrue(write_new["ok"])
        self.assertTrue(write_new["created"])
        self.assertIn("+VALUE = 1", write_new["diff"])

        write_over = bridge.edit_workspace_file(
            project="demo-rw",
            path="pkg/mod.py",
            mode="write",
            content="VALUE = 1\nFLAG = True\nFLAG = True\n",
        )
        self.assertTrue(write_over["ok"])
        self.assertFalse(write_over["created"])
        self.assertIn("+FLAG = True", write_over["diff"])

        # 6. patch 多次命中拦截 & replace_all=True
        multi_hit = bridge.edit_workspace_file(
            project="demo-rw",
            path="pkg/mod.py",
            mode="patch",
            old_text="FLAG = True",
            new_text="FLAG = False",
        )
        self.assertFalse(multi_hit["ok"])
        self.assertIn("2", multi_hit["error"])

        patch_all = bridge.edit_workspace_file(
            project="demo-rw",
            path="pkg/mod.py",
            mode="patch",
            old_text="FLAG = True",
            new_text="FLAG = False",
            replace_all=True,
        )
        self.assertTrue(patch_all["ok"])
        self.assertEqual(patch_all["replacements"], 2)
        self.assertIn("-FLAG = True", patch_all["diff"])
        self.assertIn("+FLAG = False", patch_all["diff"])

        # 7. patch 唯一命中与 diff 返回
        patch_one = bridge.edit_workspace_file(
            project="demo-rw",
            path="pkg/mod.py",
            mode="patch",
            old_text="VALUE = 1",
            new_text="VALUE = 2",
        )
        self.assertTrue(patch_one["ok"])
        self.assertEqual(patch_one["replacements"], 1)
        self.assertIn("-VALUE = 1", patch_one["diff"])
        self.assertIn("+VALUE = 2", patch_one["diff"])

        # 8. delete 文件与拒绝删目录
        del_dir = bridge.edit_workspace_file(
            project="demo-rw",
            path="pkg",
            mode="delete",
        )
        self.assertFalse(del_dir["ok"])

        del_file = bridge.edit_workspace_file(
            project="demo-rw",
            path="pkg/mod.py",
            mode="delete",
        )
        self.assertTrue(del_file["ok"])
        self.assertTrue(del_file["deleted"])
        self.assertFalse((self.proj_rw_dir / "pkg" / "mod.py").exists())

    # ---------------- run_quick_command ----------------

    def test_run_quick_command_guards_execution_and_timeout(self) -> None:
        # 1. allow_fast_exec=False 默认拦截
        denied = bridge.run_quick_command(
            project="demo-ro",
            argv=["python", "-c", "print(1)"],
        )
        self.assertFalse(denied["ok"])
        self.assertIn("allow_fast_exec", denied["error"])

        # 2. 非白名单命令拦截
        not_allowed = bridge.run_quick_command(
            project="demo-rw",
            argv=["powershell", "-Command", "Write-Output hi"],
        )
        self.assertFalse(not_allowed["ok"])
        self.assertIn("白名单", not_allowed["error"])

        # 3. 含路径分隔符或盘符伪造可执行名拦截
        for bad_exe in ["/usr/bin/python", r"C:\Python310\python.exe", r".\python.exe", "bin/git"]:
            res = bridge.run_quick_command(project="demo-rw", argv=[bad_exe, "--version"])
            self.assertFalse(res["ok"])
            self.assertIn("路径分隔符", res["error"])

        # 4. 白名单 python 正常执行与输出返回
        ok_res = bridge.run_quick_command(
            project="demo-rw",
            argv=["python", "-c", "print('fast_ok_123')"],
        )
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["exit_code"], 0)
        self.assertIn("fast_ok_123", ok_res["stdout"])

        # 5. 超时终止返回 timeout=True
        timeout_res = bridge.run_quick_command(
            project="demo-rw",
            argv=["python", "-c", "import time; time.sleep(5)"],
            timeout_seconds=1,
        )
        self.assertFalse(timeout_res["ok"])
        self.assertTrue(timeout_res.get("timeout"))
        self.assertIn("submit_hydrogen_task", timeout_res["error"])

    # ---------------- _resolve_agy_exe / _build_effective_prompt / _build_agy_cmd ----------------

    def test_resolve_agy_exe_precedence(self) -> None:
        custom_exe = str(self.tmp_root / "custom" / "agy.exe")
        which_exe = str(self.tmp_root / "bin" / "agy.exe")
        which_cmd = str(self.tmp_root / "bin" / "agy.CMD")
        local_app_data = self.tmp_root / "localappdata"
        default_exe = local_app_data / "agy" / "bin" / "agy.exe"

        # 1. AGY_EXE 环境变量优先级最高
        with (
            mock.patch.dict(bridge.os.environ, {"AGY_EXE": custom_exe, "LOCALAPPDATA": str(local_app_data)}),
            mock.patch.object(bridge.shutil, "which", return_value=which_exe),
        ):
            self.assertEqual(bridge._resolve_agy_exe(), custom_exe)

        # 2. Windows 下优先返回 shutil.which("agy.exe") 而非 agy.CMD
        def fake_which_with_exe(name: str):
            if name == "agy.exe":
                return which_exe
            if name == "agy":
                return which_cmd
            return None

        with (
            mock.patch.dict(bridge.os.environ, {"AGY_EXE": "", "LOCALAPPDATA": str(local_app_data)}),
            mock.patch.object(bridge.os, "name", "nt"),
            mock.patch.object(bridge.shutil, "which", side_effect=fake_which_with_exe),
        ):
            self.assertEqual(bridge._resolve_agy_exe(), which_exe)

        # 3. Windows 下 which("agy.exe") 为 None 但 %LOCALAPPDATA%\agy\bin\agy.exe 存在时优先返回该 .exe
        default_exe.parent.mkdir(parents=True, exist_ok=True)
        default_exe.write_text("", encoding="utf-8")

        def fake_which_only_cmd(name: str):
            if name == "agy.exe":
                return None
            if name == "agy":
                return which_cmd
            return None

        with (
            mock.patch.dict(bridge.os.environ, {"AGY_EXE": "", "LOCALAPPDATA": str(local_app_data)}),
            mock.patch.object(bridge.os, "name", "nt"),
            mock.patch.object(bridge.shutil, "which", side_effect=fake_which_only_cmd),
        ):
            self.assertEqual(bridge._resolve_agy_exe(), str(default_exe))

    def test_build_effective_prompt_and_agy_cmd(self) -> None:
        raw_prompt = "第一行需求\n第二行需求\n第三行验收标准"

        # 1. 默认附加安全前缀，且不会重复拼接
        with mock.patch.object(bridge, "DISABLE_EXTERNAL_MCP_PROMPT", True):
            effective = bridge._build_effective_prompt(raw_prompt)
            self.assertEqual(effective, f"{bridge.HEADLESS_BUILTIN_TOOLS_PREFIX}\n\n{raw_prompt}")
            self.assertEqual(bridge._build_effective_prompt(effective), effective)
            self.assertEqual(effective.count(bridge.HEADLESS_BUILTIN_TOOLS_PREFIX), 1)

        # 2. 关闭 DISABLE_EXTERNAL_MCP_PROMPT 时原样返回
        with mock.patch.object(bridge, "DISABLE_EXTERNAL_MCP_PROMPT", False):
            self.assertEqual(bridge._build_effective_prompt(raw_prompt), raw_prompt)

        # 3. _build_agy_cmd 将所有选项参数置于 -p 之前，并保留多行 Prompt 与原始 job.prompt
        job = bridge.JobState(
            job_id="job123",
            project="demo-rw",
            workdir=str(self.proj_rw_dir),
            model="gemini-helium-high",
            prompt=raw_prompt,
            skip_permissions=True,
        )
        fake_exe = r"C:\fake\agy.exe"
        with (
            mock.patch.object(bridge, "AGY_EXE", fake_exe),
            mock.patch.object(bridge, "DISABLE_EXTERNAL_MCP_PROMPT", True),
        ):
            cmd = bridge._build_agy_cmd(job, resume_conversation_id="conv-abc")

        self.assertEqual(
            cmd[:-1],
            [
                fake_exe,
                "--model",
                "gemini-helium-high",
                "--output-format",
                "json",
                "--conversation",
                "conv-abc",
                "--dangerously-skip-permissions",
                "-p",
            ],
        )
        p_index = cmd.index("-p")
        for flag in ("--model", "--output-format", "--conversation", "--dangerously-skip-permissions"):
            self.assertLess(cmd.index(flag), p_index)
        self.assertEqual(cmd[-1], f"{bridge.HEADLESS_BUILTIN_TOOLS_PREFIX}\n\n{raw_prompt}")
        self.assertEqual(job.prompt, raw_prompt)

        # 4. 关闭前缀且无 resume_conversation_id / skip_permissions 时不附加多余选项与前缀
        job_min = bridge.JobState(
            job_id="job456",
            project="demo-ro",
            workdir=str(self.proj_ro_dir),
            model="gemini-helium-high",
            prompt=raw_prompt,
            skip_permissions=False,
        )
        with (
            mock.patch.object(bridge, "AGY_EXE", fake_exe),
            mock.patch.object(bridge, "DISABLE_EXTERNAL_MCP_PROMPT", False),
        ):
            cmd_min = bridge._build_agy_cmd(job_min)
        self.assertEqual(
            cmd_min,
            [fake_exe, "--model", "gemini-helium-high", "--output-format", "json", "-p", raw_prompt],
        )


if __name__ == "__main__":
    unittest.main()
