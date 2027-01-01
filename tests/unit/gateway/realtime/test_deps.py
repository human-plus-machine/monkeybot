from __future__ import annotations

from dataclasses import FrozenInstanceError, fields
from types import SimpleNamespace

import pytest

from monkeybot.core.config.realtime_config import RealtimeConfig, RealtimeModelConfig
from monkeybot.core.config.runtime_env import REALTIME_MODEL_DIFF_KEY, ConfigTier
from monkeybot.core.config.snapshot import ConfigDiff
from monkeybot.gateway.realtime.deps import (
    LivePolicySlices,
    LivePolicySlicesProtocol,
    RealtimeDependencies,
)
from monkeybot.gateway.realtime.routes import _live_slices
from monkeybot.gateway.sse.app import gateway_runtime

_PROVIDER_PATH = "monkeybot.gateway.realtime.deps.GeminiLiveProvider"


def test_freeze_blocks_mutation() -> None:
    deps = RealtimeDependencies()
    deps.storage = None
    deps.freeze()
    with pytest.raises(RuntimeError, match="frozen"):
        deps.storage = None


class _FakeGatewayRuntime:
    def __init__(self) -> None:
        self.inspectors = ["new-inspector"]
        self.hook_manager = "new-hooks"
        self.web_search_tool = "new-search"
        self.run_command_allowed_commands = ["ls"]
        self.run_command_allowed_path_prefixes = ["./"]
        self.subagent_registry = {"helper": "new-persona"}
        self.computer_tools = ["new-tool"]
        self.computer_approvals_persist = "new-persist"
        self.grants_persist = "new-grants-persist"
        self.verdict_mailbox = "new-mailbox"


def test_sync_live_slices_updates_reloadable_fields_after_freeze() -> None:
    deps = RealtimeDependencies()
    deps.freeze()

    deps.sync_live_slices(_FakeGatewayRuntime())

    assert deps.inspectors == ["new-inspector"]
    assert deps.hook_manager == "new-hooks"
    assert deps.web_search_tool == "new-search"
    assert deps.run_command_allowed_commands == ["ls"]
    assert deps.subagent_registry == {"helper": "new-persona"}
    assert deps.computer_tools == ["new-tool"]
    assert deps.computer_approvals_persist == "new-persist"
    assert deps.grants_persist == "new-grants-persist"
    assert deps.verdict_mailbox == "new-mailbox"
    with pytest.raises(RuntimeError, match="frozen"):
        deps.storage = None


def test_sync_live_slices_rebuilds_provider_and_leaves_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deps = RealtimeDependencies()
    sentinel_storage = object()
    deps.storage = sentinel_storage  # type: ignore[assignment]
    old_provider = object()
    deps.realtime_provider = old_provider  # type: ignore[assignment]
    deps.freeze()

    rebuilt = object()
    monkeypatch.setattr(_PROVIDER_PATH, lambda *args, **kwargs: rebuilt)

    deps.sync_live_slices(_FakeGatewayRuntime())

    assert deps.realtime_provider is rebuilt
    assert deps.storage is sentinel_storage


def test_sync_live_slices_raises_when_source_is_missing_a_slice() -> None:
    deps = RealtimeDependencies()
    deps.freeze()
    source = _FakeGatewayRuntime()
    del source.inspectors
    with pytest.raises(AttributeError, match="inspectors"):
        deps.sync_live_slices(source)


def test_reloadable_slices_match_live_policy_protocol() -> None:
    field_names = tuple(f.name for f in fields(LivePolicySlices))
    assert field_names == RealtimeDependencies._RELOADABLE_SLICES
    assert all(hasattr(LivePolicySlicesProtocol, name) for name in field_names)


def test_sync_live_slices_swaps_frozen_snapshot_atomically() -> None:
    deps = RealtimeDependencies()
    deps.inspectors = ["old-inspector"]  # type: ignore[list-item]
    deps.freeze()
    before = deps.live_slices

    deps.sync_live_slices(_FakeGatewayRuntime())

    after = deps.live_slices
    assert after is not before
    assert isinstance(after, LivePolicySlices)
    assert before.inspectors == ["old-inspector"]
    assert after.inspectors == ["new-inspector"]
    with pytest.raises(FrozenInstanceError):
        after.inspectors = []  # type: ignore[misc]


def test_sync_live_slices_preserves_previous_snapshot_on_missing_slice() -> None:
    deps = RealtimeDependencies()
    deps.inspectors = ["old-inspector"]  # type: ignore[list-item]
    deps.freeze()
    before = deps.live_slices
    source = _FakeGatewayRuntime()
    del source.grants_persist

    with pytest.raises(AttributeError, match="grants_persist"):
        deps.sync_live_slices(source)

    assert deps.live_slices is before
    assert deps.inspectors == ["old-inspector"]


@pytest.mark.parametrize(
    "changed_key",
    [
        REALTIME_MODEL_DIFF_KEY,
        "MODEL_PROVIDER",
        "GEMINI_API_KEY",
        "GOOGLE_CLOUD_PROJECT",
        "VERTEX_AI_PROJECT_ID",
        "VERTEX_AI_LOCATION",
    ],
)
def test_sync_live_slices_rebuilds_provider_for_provider_or_credential_diff(
    monkeypatch: pytest.MonkeyPatch,
    changed_key: str,
) -> None:
    deps = RealtimeDependencies()
    old_provider = object()
    deps.realtime_provider = old_provider  # type: ignore[assignment]
    deps.freeze()

    rebuilt = object()
    monkeypatch.setattr(_PROVIDER_PATH, lambda *args, **kwargs: rebuilt)
    diff = ConfigDiff(
        noop=False,
        changed_env_keys=frozenset({changed_key}),
        changed_content=frozenset(),
        tiers=frozenset({ConfigTier.REBUILD}),
    )

    deps.sync_live_slices(_FakeGatewayRuntime(), diff=diff)

    assert deps.realtime_provider is rebuilt


def test_sync_live_slices_skips_provider_rebuild_for_unrelated_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deps = RealtimeDependencies()
    old_provider = object()
    deps.realtime_provider = old_provider  # type: ignore[assignment]
    deps.freeze()

    rebuilt = object()
    monkeypatch.setattr(_PROVIDER_PATH, lambda *args, **kwargs: rebuilt)
    diff = ConfigDiff(
        noop=False,
        changed_env_keys=frozenset({"MODEL_TEMPERATURE"}),
        changed_content=frozenset(),
        tiers=frozenset({ConfigTier.REBUILD}),
    )

    deps.sync_live_slices(_FakeGatewayRuntime(), diff=diff)

    assert deps.inspectors == ["new-inspector"]
    assert deps.realtime_provider is old_provider


def test_bind_realtime_provider_honors_realtime_model_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SimpleNamespace(
        current_or_none=lambda: SimpleNamespace(
            realtime=RealtimeConfig(model=RealtimeModelConfig(provider="google_genai"))
        )
    )
    monkeypatch.setattr(
        "monkeybot.gateway.realtime.deps.get_config_store",
        lambda: store,
    )
    monkeypatch.setenv("MODEL_PROVIDER", "google_vertexai")
    monkeypatch.setenv("GEMINI_API_KEY", "live-key")

    captured: list[object] = []

    def _capture(*, api_key: str | None = None) -> object:
        captured.append(api_key)
        return object()

    monkeypatch.setattr(_PROVIDER_PATH, _capture)

    RealtimeDependencies().bind_realtime_provider()

    assert captured == ["live-key"]


def test_live_slices_read_through_gateway_runtime_when_mcp_shared() -> None:
    mcp = object()
    prev = gateway_runtime.mcp
    prev_inspectors = gateway_runtime.inspectors
    try:
        gateway_runtime.mcp = mcp  # type: ignore[assignment]
        gateway_runtime.inspectors = ["fresh"]  # type: ignore[list-item]
        deps = RealtimeDependencies()
        deps.mcp = mcp  # type: ignore[assignment]
        deps.inspectors = ["stale"]
        live = _live_slices(deps)
        assert live is gateway_runtime
        assert live.inspectors == ["fresh"]
    finally:
        gateway_runtime.mcp = prev
        gateway_runtime.inspectors = prev_inspectors


def test_live_slices_keep_deps_when_mcp_is_not_shared() -> None:
    deps = RealtimeDependencies()
    deps.inspectors = ["only-deps"]  # type: ignore[list-item]
    assert _live_slices(deps) is deps.live_slices
    assert _live_slices(deps).inspectors == ["only-deps"]
