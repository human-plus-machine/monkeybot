from __future__ import annotations

import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from monkeybot.core.tools.sandbox_executor import SandboxConfig, SandboxExecutor, _volume_name
from monkeybot.core.tools.terminal import ExecutionResult, SecurityError
from testkit.sandbox import (
    _make_create_mock,
    _make_execution,
    _make_opensandbox_module,
    _mock_sandbox,
    _opensandbox_sys_modules,
)


class TestSandboxConfigFromEnv:
    def test_defaults_when_no_env_vars_set(self, monkeypatch):
        for key in (
            "SANDBOX_ENABLED",
            "SANDBOX_SERVER_URL",
            "SANDBOX_IMAGE",
            "SANDBOX_API_KEY",
            "SANDBOX_AUTH_TOKEN",
            "SANDBOX_TTL_SECONDS",
            "SANDBOX_USE_SERVER_PROXY",
            "SANDBOX_SHARED_FILESYSTEM",
            "SANDBOX_PREWARM",
        ):
            monkeypatch.delenv(key, raising=False)

        cfg = SandboxConfig.from_env()

        assert cfg.enabled is False
        assert cfg.server_url == "http://localhost:8080"
        assert cfg.image == "python:3.12"
        assert cfg.api_key is None
        assert cfg.ttl_seconds == 1800
        assert cfg.use_server_proxy is True
        assert cfg.shared_filesystem is True
        assert cfg.prewarm is True

    @pytest.mark.case("T1-SBX-12")
    def test_prewarm_false_when_env_disabled(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_PREWARM", "false")
        assert SandboxConfig.from_env().prewarm is False

    def test_use_server_proxy_false_when_env_disabled(self, monkeypatch):
        for key in (
            "SANDBOX_ENABLED",
            "SANDBOX_SERVER_URL",
            "SANDBOX_IMAGE",
            "SANDBOX_API_KEY",
            "SANDBOX_TTL_SECONDS",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("SANDBOX_USE_SERVER_PROXY", "false")
        assert SandboxConfig.from_env().use_server_proxy is False

    def test_enabled_true_lowercase(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_ENABLED", "true")
        assert SandboxConfig.from_env().enabled is True

    def test_enabled_true_uppercase(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_ENABLED", "TRUE")
        assert SandboxConfig.from_env().enabled is True

    def test_enabled_false(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_ENABLED", "false")
        assert SandboxConfig.from_env().enabled is False

    def test_enabled_1_is_not_true(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_ENABLED", "1")
        assert SandboxConfig.from_env().enabled is False

    def test_enabled_yes_is_not_true(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_ENABLED", "yes")
        assert SandboxConfig.from_env().enabled is False

    def test_custom_server_url(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_SERVER_URL", "http://myserver:9090")
        assert SandboxConfig.from_env().server_url == "http://myserver:9090"

    def test_custom_image(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_IMAGE", "python:3.11")
        assert SandboxConfig.from_env().image == "python:3.11"

    def test_api_key_set(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_API_KEY", "secret-key")
        assert SandboxConfig.from_env().api_key == "secret-key"

    def test_api_key_empty_string_becomes_none(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_API_KEY", "")
        assert SandboxConfig.from_env().api_key is None

    def test_custom_ttl(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_TTL_SECONDS", "600")
        assert SandboxConfig.from_env().ttl_seconds == 600

    def test_auth_token_alias_and_remote_compute_mode(self, monkeypatch):
        monkeypatch.delenv("SANDBOX_API_KEY", raising=False)
        monkeypatch.setenv("SANDBOX_AUTH_TOKEN", "token")
        monkeypatch.setenv("SANDBOX_SHARED_FILESYSTEM", "false")
        cfg = SandboxConfig.from_env()
        assert cfg.api_key == "token"
        assert cfg.shared_filesystem is False

    def test_invalid_ttl_raises_value_error(self, monkeypatch):
        monkeypatch.setenv("SANDBOX_TTL_SECONDS", "notanint")
        with pytest.raises(ValueError, match="SANDBOX_TTL_SECONDS"):
            SandboxConfig.from_env()

    def test_from_env_reads_pinned_config_not_process_snapshot(self, tmp_path, monkeypatch):
        from monkeybot.core.config import reset_runtime_env_state_for_tests
        from monkeybot.core.config.snapshot import build_runtime_config

        reset_runtime_env_state_for_tests()
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("SANDBOX_ENABLED", raising=False)
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        (cfg_dir / "monkeybot.yaml").write_text(
            "sandbox:\n  enabled: true\n  image: python:3.11\n",
            encoding="utf-8",
        )
        pinned = build_runtime_config(agent_root=tmp_path)
        monkeypatch.setenv("SANDBOX_ENABLED", "false")
        monkeypatch.setenv("SANDBOX_IMAGE", "python:3.12")
        cfg = SandboxConfig.from_env(pinned)
        assert cfg.enabled is True
        assert cfg.image == "python:3.11"
        reset_runtime_env_state_for_tests()


class TestSandboxExecutorAllowlist:
    def _executor(self, tmp_path):
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        return SandboxExecutor(cfg, tmp_path)

    @pytest.mark.asyncio
    async def test_blocked_command_raises_security_error_before_sandbox_create(self, tmp_path):
        executor = self._executor(tmp_path)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            with pytest.raises(SecurityError, match="not allowed"):
                await executor.execute("rm", ["-rf", "/"])

        mock_cls.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_allowed_command_passes_allowlist(self, tmp_path):
        executor = self._executor(tmp_path)
        mock_cls, sandbox = _make_create_mock(_mock_sandbox(_make_execution(stdout_text="hi")))
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            result = await executor.execute("echo", ["hi"])

        assert result.stdout == "hi"
        mock_cls.create.assert_called_once()

    @pytest.mark.asyncio
    async def test_curl_is_blocked(self, tmp_path):
        executor = self._executor(tmp_path)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            with pytest.raises(SecurityError):
                await executor.execute("curl", ["https://example.com"])

        mock_cls.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_wget_is_blocked(self, tmp_path):
        executor = self._executor(tmp_path)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            with pytest.raises(SecurityError):
                await executor.execute("wget", ["https://example.com"])

        mock_cls.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_mempalace_non_search_is_blocked(self, tmp_path):
        executor = self._executor(tmp_path)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            with pytest.raises(SecurityError, match="only 'search' is permitted"):
                await executor.execute("mempalace", ["repair", "rebuild-index"])

        mock_cls.create.assert_not_called()


class TestSandboxExecutorLazyCreation:
    def _executor(self, tmp_path):
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        return SandboxExecutor(cfg, tmp_path)

    @pytest.mark.asyncio
    async def test_sandbox_created_on_first_execute(self, tmp_path):
        executor = self._executor(tmp_path)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            await executor.execute("echo", ["hello"])

        mock_cls.create.assert_called_once()

    @pytest.mark.asyncio
    async def test_sandbox_reused_on_second_execute(self, tmp_path):
        executor = self._executor(tmp_path)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            await executor.execute("echo", ["first"])
            await executor.execute("echo", ["second"])

        mock_cls.create.assert_called_once()

    @pytest.mark.asyncio
    async def test_aclose_before_execute_is_noop(self, tmp_path):
        executor = self._executor(tmp_path)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            await executor.aclose()

        mock_cls.create.assert_not_called()


class TestSandboxExecutorLayoutMounts:
    @pytest.mark.asyncio
    async def test_mounts_workspace_rw_and_skills_ro(self, tmp_path):
        workspace = tmp_path / "workspace"
        skills = tmp_path / "skills"
        workspace.mkdir()
        skills.mkdir()
        cfg = SandboxConfig(True, "http://localhost:8080", None, "test", 30)
        executor = SandboxExecutor(cfg, workspace, skills_path=skills)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            await executor.execute("echo", ["ok"])

        volumes = mock_cls.create.call_args.kwargs["volumes"]
        assert [(v.host.path, v.readOnly) for v in volumes[:2]] == [
            (str(workspace.resolve()), False),
            (str(skills.resolve()), True),
        ]

    @pytest.mark.asyncio
    async def test_mounts_artifacts_rw_when_declared(self, tmp_path):
        workspace = tmp_path / "workspace"
        skills = tmp_path / "skills"
        artifacts = tmp_path / "artifacts"
        workspace.mkdir()
        skills.mkdir()
        artifacts.mkdir()
        cfg = SandboxConfig(True, "http://localhost:8080", None, "test", 30)
        executor = SandboxExecutor(cfg, workspace, skills_path=skills, artifacts_path=artifacts)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            await executor.execute("echo", ["ok"])

        volumes = mock_cls.create.call_args.kwargs["volumes"]
        assert [(v.host.path, v.readOnly) for v in volumes[:3]] == [
            (str(workspace.resolve()), False),
            (str(skills.resolve()), True),
            (str(artifacts.resolve()), False),
        ]

    @pytest.mark.asyncio
    async def test_no_artifacts_volume_when_not_declared(self, tmp_path):
        workspace = tmp_path / "workspace"
        skills = tmp_path / "skills"
        workspace.mkdir()
        skills.mkdir()
        cfg = SandboxConfig(True, "http://localhost:8080", None, "test", 30)
        executor = SandboxExecutor(cfg, workspace, skills_path=skills)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            await executor.execute("echo", ["ok"])

        volumes = mock_cls.create.call_args.kwargs["volumes"]
        assert [(v.host.path, v.readOnly) for v in volumes] == [
            (str(workspace.resolve()), False),
            (str(skills.resolve()), True),
        ]

    @pytest.mark.asyncio
    async def test_remote_compute_mode_never_mounts_and_uses_tmp(self, tmp_path):
        workspace = tmp_path / "workspace"
        skills = tmp_path / "skills"
        workspace.mkdir()
        skills.mkdir()
        cfg = SandboxConfig(
            True, "https://remote.example", None, "test", 30, shared_filesystem=False
        )
        executor = SandboxExecutor(cfg, workspace, skills_path=skills)
        mock_cls, sandbox = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            await executor.execute("echo", ["ok"])

        assert mock_cls.create.call_args.kwargs["volumes"] == []
        assert sandbox.commands.run.call_args.kwargs["opts"].working_directory == "/tmp"

    @pytest.mark.asyncio
    async def test_remote_compute_mode_allows_none_cwd_and_rejects_workspace_cwd(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        cfg = SandboxConfig(
            True, "https://remote.example", None, "test", 30, shared_filesystem=False
        )
        executor = SandboxExecutor(cfg, workspace)
        assert executor.shared_filesystem is False
        mock_cls, sandbox = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            with pytest.raises(SecurityError, match="compute-only"):
                await executor.execute("python3", ["--version"], cwd=workspace)
            mock_cls.create.assert_not_called()
            result = await executor.execute("python3", ["--version"], cwd=None)

        assert result.exit_code == 0
        mock_cls.create.assert_called_once()
        assert sandbox.commands.run.call_args.kwargs["opts"].working_directory == "/tmp"

    @pytest.mark.asyncio
    async def test_remote_compute_mode_rejects_paths_under_workspace_or_skills(self, tmp_path):
        workspace = tmp_path / "workspace"
        skills = tmp_path / "skills"
        workspace.mkdir()
        skills.mkdir()
        cfg = SandboxConfig(
            True, "https://remote.example", None, "test", 30, shared_filesystem=False
        )
        executor = SandboxExecutor(cfg, workspace, skills_path=skills)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            with pytest.raises(SecurityError, match="compute-only"):
                await executor.execute("echo", ["ok"], cwd=workspace / "nested")
            with pytest.raises(SecurityError, match="compute-only"):
                await executor.execute("cat", [str(skills / "SKILL.md")])
            with pytest.raises(SecurityError, match="compute-only"):
                await executor.execute("bash", ["-c", f"cat {workspace / 'input.txt'}"])

        mock_cls.create.assert_not_called()

    def test_remote_compute_mode_only_rejects_absolute_mounted_paths(self, tmp_path):
        workspace = tmp_path / "agent"
        skills = workspace / "skills"
        workspace.mkdir()
        skills.mkdir()
        cfg = SandboxConfig(
            True, "https://remote.example", None, "test", 30, shared_filesystem=False
        )
        executor = SandboxExecutor(cfg, workspace, skills_path=skills)
        input_file = workspace / "input.txt"

        assert executor._remote_requests_mounted_path(
            ["-c", f"python -c 'open(\"{input_file}\")'"], None
        )
        assert (
            executor._remote_requests_mounted_path(["-c", "cat ./skills/browser/SKILL.md"], None)
            is False
        )
        assert (
            executor._remote_requests_mounted_path(["-c", f"cat {workspace}-extra/input.txt"], None)
            is False
        )


_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
_SF_WORKSPACE = "/tmp/sf-workspaces/routine-06ae18c8-48d8-73b2-8000-411c94a86dc2"


class TestVolumeNames:
    def test_sf_routine_paths_are_valid_dns_labels(self):
        run_id = "0f1e2d3c"
        for path in (
            _SF_WORKSPACE,
            f"{_SF_WORKSPACE}/.turns/{run_id}/skills",
            f"{_SF_WORKSPACE}/.turns/{run_id}/artifacts",
        ):
            name = _volume_name(path, "workspace")
            assert _DNS_LABEL.match(name), name
            assert len(name) <= 63

    @pytest.mark.asyncio
    async def test_executor_sends_only_valid_names(self, tmp_path):
        workspace = tmp_path / ("w" * 40) / "routine-06ae18c8-48d8-73b2-8000-411c94a86dc2"
        skills = workspace / ".turns" / "run-1" / "skills"
        artifacts = workspace / ".turns" / "run-1" / "artifacts"
        skills.mkdir(parents=True)
        artifacts.mkdir(parents=True)
        cfg = SandboxConfig(True, "http://localhost:8080", None, "test", 30)
        executor = SandboxExecutor(cfg, workspace, skills_path=skills, artifacts_path=artifacts)
        mock_cls, _ = _make_create_mock()
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            await executor.execute("echo", ["ok"])

        names = [v.name for v in mock_cls.create.call_args.kwargs["volumes"]]
        assert len(names) == 3
        assert all(_DNS_LABEL.match(n) and len(n) <= 63 for n in names), names
        assert len(set(names)) == 3

    def test_paths_sharing_first_63_chars_get_different_names(self):
        base = "/" + "a" * 70
        assert _volume_name(f"{base}/skills", "x") != _volume_name(f"{base}/artifacts", "x")

    def test_same_path_gives_same_name(self):
        assert _volume_name(_SF_WORKSPACE, "x") == _volume_name(_SF_WORKSPACE, "x")

    @pytest.mark.parametrize("path", ["", "///", "+++"])
    def test_empty_or_all_symbol_path_falls_back(self, path):
        name = _volume_name(path, "workspace")
        assert re.fullmatch(r"workspace-[0-9a-f]{8}", name)

    def test_short_path_keeps_readable_prefix(self):
        assert re.fullmatch(r"a-b-[0-9a-f]{8}", _volume_name("/a/b", "workspace"))

    def test_runs_of_invalid_chars_collapse(self):
        assert re.fullmatch(r"a-b-[0-9a-f]{8}", _volume_name("/a//..__b", "workspace"))


class TestSandboxExecutorSdkNotInstalled:
    @pytest.mark.asyncio
    async def test_missing_sdk_raises_runtime_error_with_install_hint(self, tmp_path):
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        executor = SandboxExecutor(cfg, tmp_path)

        with (
            patch.dict(
                sys.modules,
                {
                    "opensandbox": None,
                    "opensandbox.config": None,
                    "opensandbox.models.sandboxes": None,
                    "opensandbox.models.execd": None,
                },
            ),
            pytest.raises(RuntimeError) as exc_info,
        ):
            await executor.execute("echo", ["hello"])

        msg = str(exc_info.value)
        assert "pip install" in msg
        assert "[sandbox]" in msg


class TestSandboxExecutorResultMapping:
    def _executor(self, tmp_path):
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        return SandboxExecutor(cfg, tmp_path)

    @pytest.mark.asyncio
    async def test_success_result_mapped_correctly(self, tmp_path):
        executor = self._executor(tmp_path)
        execution = _make_execution(exit_code=0, stdout_text="hello", stderr_text="")
        mock_cls, _ = _make_create_mock(_mock_sandbox(execution))
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            result = await executor.execute("echo", ["hello"])

        assert isinstance(result, ExecutionResult)
        assert result.exit_code == 0
        assert result.stdout == "hello"
        assert result.stderr == ""

    @pytest.mark.asyncio
    async def test_nonzero_exit_does_not_raise(self, tmp_path):
        executor = self._executor(tmp_path)
        execution = _make_execution(exit_code=1, stderr_text="oops")
        mock_cls, _ = _make_create_mock(_mock_sandbox(execution))
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            result = await executor.execute("python3", ["-c", "exit(1)"])

        assert result.exit_code == 1
        assert result.stderr == "oops"

    @pytest.mark.asyncio
    async def test_empty_stdout_list_does_not_crash(self, tmp_path):
        executor = self._executor(tmp_path)
        execution = _make_execution(exit_code=0)
        mock_cls, _ = _make_create_mock(_mock_sandbox(execution))
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            result = await executor.execute("echo", [])

        assert result.stdout == ""
        assert result.stderr == ""

    @pytest.mark.asyncio
    async def test_none_exit_code_defaults_to_zero(self, tmp_path):
        executor = self._executor(tmp_path)
        execution = _make_execution(exit_code=None)
        mock_cls, _ = _make_create_mock(_mock_sandbox(execution))
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            result = await executor.execute("echo", [])

        assert result.exit_code == 0

    @pytest.mark.asyncio
    async def test_stderr_captured_alongside_stdout(self, tmp_path):
        executor = self._executor(tmp_path)
        execution = _make_execution(exit_code=0, stdout_text="out", stderr_text="err")
        mock_cls, _ = _make_create_mock(_mock_sandbox(execution))
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            result = await executor.execute("python3", ["-c", "pass"])

        assert result.stdout == "out"
        assert result.stderr == "err"


class TestSandboxExecutorCleanup:
    def _executor(self, tmp_path):
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        return SandboxExecutor(cfg, tmp_path)

    @pytest.mark.case("T1-SBX-13")
    @pytest.mark.asyncio
    async def test_aclose_calls_kill_and_clears_sandbox(self, tmp_path):
        executor = self._executor(tmp_path)
        sandbox = _mock_sandbox()
        mock_cls, _ = _make_create_mock(sandbox)
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            await executor.execute("echo", [])
            await executor.aclose()

        sandbox.kill.assert_called_once()
        assert executor._sandbox is None

    @pytest.mark.asyncio
    async def test_aclose_is_idempotent(self, tmp_path):
        executor = self._executor(tmp_path)
        sandbox = _mock_sandbox()
        mock_cls, _ = _make_create_mock(sandbox)
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            await executor.execute("echo", [])
            await executor.aclose()
            await executor.aclose()

        sandbox.kill.assert_called_once()

    @pytest.mark.asyncio
    async def test_aclose_swallows_kill_exception(self, tmp_path):
        executor = self._executor(tmp_path)
        sandbox = _mock_sandbox()
        sandbox.kill = AsyncMock(side_effect=RuntimeError("container gone"))
        mock_cls, _ = _make_create_mock(sandbox)
        osb = _make_opensandbox_module(mock_cls)

        with patch.dict(sys.modules, _opensandbox_sys_modules(osb)):
            await executor.execute("echo", [])
            await executor.aclose()

        assert executor._sandbox is None


class TestSandboxExecutorWorkspaceMount:
    def _patch_modules(self, mock_cls):
        osb = _make_opensandbox_module(mock_cls)
        return osb, _opensandbox_sys_modules(osb)

    @pytest.mark.asyncio
    async def test_palace_is_not_mounted_into_sandbox(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path / "memory" / "mempalace"))
        abs_path = str(tmp_path.resolve())
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        executor = SandboxExecutor(cfg, tmp_path)
        mock_cls, _ = _make_create_mock()
        osb, patches = self._patch_modules(mock_cls)

        with patch.dict(sys.modules, patches):
            await executor.execute("echo", [])

        _, kwargs = mock_cls.create.call_args
        volumes = kwargs.get("volumes", [])
        assert len(volumes) == 1
        assert volumes[0].host.path == abs_path
        env = kwargs.get("env") or {}
        assert "MEMPALACE_PALACE_PATH" not in env
        assert "MEMORY_STORAGE_URI" not in env

    @pytest.mark.asyncio
    async def test_absolute_workspace_path_in_volume(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_PALACE_PATH", raising=False)
        abs_path = str(tmp_path.resolve())
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        executor = SandboxExecutor(cfg, tmp_path)
        mock_cls, _ = _make_create_mock()
        osb, patches = self._patch_modules(mock_cls)

        with patch.dict(sys.modules, patches):
            await executor.execute("echo", [])

        _, kwargs = mock_cls.create.call_args
        volumes = kwargs.get("volumes", [])
        assert len(volumes) == 1
        vol = volumes[0]
        assert vol.host.path == abs_path
        assert vol.mountPath == abs_path
        assert vol.readOnly is False
        env = kwargs.get("env") or {}
        assert env.get("MONKEYBOT_WORKSPACE_ROOT") == abs_path
        assert env.get("WORKSPACE_ROOT") == abs_path

    @pytest.mark.asyncio
    async def test_gcp_credentials_mounted_when_present(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_PALACE_PATH", raising=False)
        creds = tmp_path / "gcp.json"
        creds.write_text('{"type":"service_account"}', encoding="utf-8")
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(creds))
        monkeypatch.setenv("VERTEX_AI_PROJECT_ID", "my-project")

        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        executor = SandboxExecutor(cfg, tmp_path)
        mock_cls, _ = _make_create_mock()
        osb, patches = self._patch_modules(mock_cls)

        with patch.dict(sys.modules, patches):
            await executor.execute("echo", [])

        _, kwargs = mock_cls.create.call_args
        volumes = kwargs.get("volumes", [])
        assert len(volumes) == 2
        cred_vol = volumes[1]
        assert cred_vol.host.path == str(creds.resolve())
        assert cred_vol.mountPath == str(creds.resolve())
        assert cred_vol.readOnly is True
        env = kwargs.get("env") or {}
        assert env["GOOGLE_APPLICATION_CREDENTIALS"] == str(creds.resolve())
        assert env["VERTEX_AI_PROJECT_ID"] == "my-project"

    @pytest.mark.asyncio
    async def test_relative_workspace_resolved_to_absolute(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        executor = SandboxExecutor(cfg, Path("."))
        mock_cls, _ = _make_create_mock()
        osb, patches = self._patch_modules(mock_cls)

        with patch.dict(sys.modules, patches):
            await executor.execute("echo", [])

        _, kwargs = mock_cls.create.call_args
        volumes = kwargs.get("volumes", [])
        assert Path(volumes[0].host.path).is_absolute()

    @pytest.mark.asyncio
    async def test_server_url_forwarded_as_connection_config_domain(self, tmp_path):
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://custom-server:9999",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        executor = SandboxExecutor(cfg, tmp_path)
        mock_cls, _ = _make_create_mock()
        osb, patches = self._patch_modules(mock_cls)

        with patch.dict(sys.modules, patches):
            await executor.execute("echo", [])

        osb.config.ConnectionConfig.assert_called_once()
        _, cc_kwargs = osb.config.ConnectionConfig.call_args
        assert cc_kwargs.get("domain") == "custom-server:9999"
        assert cc_kwargs.get("protocol") == "http"
        assert cc_kwargs.get("use_server_proxy") is True

    @pytest.mark.asyncio
    async def test_https_server_url_forwarded_correctly(self, tmp_path):
        cfg = SandboxConfig(
            enabled=True,
            server_url="https://secure-server:443",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        executor = SandboxExecutor(cfg, tmp_path)
        mock_cls, _ = _make_create_mock()
        osb, patches = self._patch_modules(mock_cls)

        with patch.dict(sys.modules, patches):
            await executor.execute("echo", [])

        _, cc_kwargs = osb.config.ConnectionConfig.call_args
        assert cc_kwargs.get("domain") == "secure-server:443"
        assert cc_kwargs.get("protocol") == "https"
        assert cc_kwargs.get("use_server_proxy") is True

    @pytest.mark.asyncio
    async def test_invalid_server_url_raises_value_error(self, tmp_path):
        cfg = SandboxConfig(
            enabled=True,
            server_url="not-a-url",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        executor = SandboxExecutor(cfg, tmp_path)
        mock_cls, _ = _make_create_mock()
        osb, patches = self._patch_modules(mock_cls)

        with patch.dict(sys.modules, patches):
            with pytest.raises(ValueError, match="SANDBOX_SERVER_URL"):
                await executor.execute("echo", [])

    @pytest.mark.asyncio
    async def test_api_key_passed_via_connection_config(self, tmp_path):
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key="mykey",
            image="python:3.12",
            ttl_seconds=1800,
        )
        executor = SandboxExecutor(cfg, tmp_path)
        mock_cls, _ = _make_create_mock()
        osb, patches = self._patch_modules(mock_cls)

        with patch.dict(sys.modules, patches):
            await executor.execute("echo", [])

        _, cc_kwargs = osb.config.ConnectionConfig.call_args
        assert cc_kwargs.get("api_key") == "mykey"
        assert cc_kwargs.get("use_server_proxy") is True

    @pytest.mark.asyncio
    async def test_cwd_forwarded_as_working_directory_in_shared_filesystem_mode(self, tmp_path):
        subdir = tmp_path / "subdir"
        subdir.mkdir()
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        executor = SandboxExecutor(cfg, tmp_path)
        mock_cls, sandbox = _make_create_mock()
        osb, patches = self._patch_modules(mock_cls)

        with patch.dict(sys.modules, patches):
            await executor.execute("echo", ["hi"], cwd=subdir)

        opts = sandbox.commands.run.call_args.kwargs["opts"]
        assert opts.working_directory == str(subdir.resolve())

    @pytest.mark.asyncio
    async def test_api_key_none_when_not_set(self, tmp_path):
        cfg = SandboxConfig(
            enabled=True,
            server_url="http://localhost:8080",
            api_key=None,
            image="python:3.12",
            ttl_seconds=1800,
        )
        executor = SandboxExecutor(cfg, tmp_path)
        mock_cls, _ = _make_create_mock()
        osb, patches = self._patch_modules(mock_cls)

        with patch.dict(sys.modules, patches):
            await executor.execute("echo", [])

        _, cc_kwargs = osb.config.ConnectionConfig.call_args
        assert cc_kwargs.get("api_key") is None
        assert cc_kwargs.get("use_server_proxy") is True


@pytest.mark.asyncio
async def test_slow_get_status_does_not_block_kill(tmp_path: Path) -> None:
    import asyncio
    from types import SimpleNamespace

    from monkeybot.core.tools.background_jobs import JobStatus

    cfg = SandboxConfig(
        enabled=True,
        server_url="http://localhost:8080",
        api_key=None,
        image="python:3.12",
        ttl_seconds=1800,
    )
    executor = SandboxExecutor(cfg, tmp_path)
    job = executor._jobs.allocate(
        "sleep", ["60"], effective=60, hit_ceiling=False, log_dir=tmp_path
    )
    job.remote_id = "remote-1"

    poll_started = asyncio.Event()
    interrupted = asyncio.Event()

    class _SlowDriver:
        async def status(self, _remote_id: str) -> object:
            poll_started.set()
            await asyncio.sleep(30)
            return SimpleNamespace(running=True, exit_code=None, error=None)

        async def pull_logs(self, _job: object) -> None:
            return None

        async def interrupt(self, _remote_id: str) -> None:
            interrupted.set()

    await executor._jobs.adopt_remote(job, _SlowDriver(), poll_interval=60.0)
    status_task = asyncio.create_task(executor.get_status(job.job_id))
    await asyncio.wait_for(poll_started.wait(), timeout=2.0)

    killed = await asyncio.wait_for(executor.kill(job.job_id), timeout=2.0)
    await asyncio.wait_for(status_task, timeout=2.0)

    assert interrupted.is_set()
    assert killed.status is JobStatus.KILLED
