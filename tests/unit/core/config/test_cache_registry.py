from __future__ import annotations

from monkeybot.core.config.cache_registry import invalidate_config_caches
from monkeybot.core.context.tool_output_policy import cached_tool_output_policies
from monkeybot.core.tools.core_tool_executor import workspace_settings_from_config
from monkeybot.core.tools.spill_inventory import spill_budgets_from_window


def test_invalidate_config_caches_clears_all_registered_caches() -> None:
    invalidate_config_caches()
    cached_tool_output_policies()
    workspace_settings_from_config()
    spill_budgets_from_window(128_000)

    assert cached_tool_output_policies.cache_info().currsize >= 1
    assert workspace_settings_from_config.cache_info().currsize >= 1
    assert spill_budgets_from_window.cache_info().currsize >= 1

    invalidate_config_caches()

    assert cached_tool_output_policies.cache_info().currsize == 0
    assert workspace_settings_from_config.cache_info().currsize == 0
    assert spill_budgets_from_window.cache_info().currsize == 0
