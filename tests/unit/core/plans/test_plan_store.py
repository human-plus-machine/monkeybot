"""T1-CTX-04: PlanStore markdown checklist parsing, path safety, active selection, and prompt formatting."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from monkeybot.core.plans import PlanStore, parse_plan_markdown


@pytest.mark.case("T1-CTX-04")
def test_parse_plan_markdown_ignores_fenced_code_blocks() -> None:
    md = """\
# Feature Plan

- [x] First step done
* [X] Second step uppercase X
- [ ] Third step open

```markdown
- [ ] Ignored inside backtick fence
```

~~~text
- [x] Ignored inside tilde fence
~~~

+ [ ] Fourth step open
"""
    items = parse_plan_markdown(md)
    assert [(i.index, i.checked, i.text) for i in items] == [
        (1, True, "First step done"),
        (2, True, "Second step uppercase X"),
        (3, False, "Third step open"),
        (4, False, "Fourth step open"),
    ]


@pytest.mark.case("T1-CTX-04")
def test_plan_store_list_get_active_and_safety(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    plans = ws / ".monkeybot" / "plans"
    plans.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("# Secret\n- [ ] Do not read\n", encoding="utf-8")

    older = plans / "older.md"
    older.write_text("# Older Plan\n- [ ] Still open\n", encoding="utf-8")
    newer_done = plans / "done.md"
    newer_done.write_text("# Done Plan\n- [x] All complete\n", encoding="utf-8")
    newest_open = plans / "nested" / "current.md"
    newest_open.parent.mkdir(parents=True)
    newest_open.write_text("# Current Plan\n- [x] Setup\n- [ ] Implement core\n", encoding="utf-8")

    os.utime(older, (1000, 1000))
    os.utime(newest_open, (2000, 2000))
    os.utime(newer_done, (3000, 3000))

    # Symlink escaping outside plans root must be ignored
    (plans / "escape.md").symlink_to(outside)

    store = PlanStore(ws, ".monkeybot/plans")
    listed = store.list_plans()
    assert [p.path for p in listed] == [
        ".monkeybot/plans/done.md",
        ".monkeybot/plans/nested/current.md",
        ".monkeybot/plans/older.md",
    ]

    # Auto-active selects newest plan with unchecked items (skipping newer all-done)
    active = store.get_active_plan()
    assert active is not None
    assert active.path == ".monkeybot/plans/nested/current.md"
    assert active.done == 1
    assert active.total == 2
    assert active.next_item is not None and active.next_item.text == "Implement core"

    # Explicit relative selection (both workspace-relative and plans-dir-relative)
    explicit = store.get_active_plan("older.md")
    assert explicit is not None
    assert explicit.path == ".monkeybot/plans/older.md"

    # Traversal / absolute / symlink escapes return None
    assert store.get_plan("../outside.md") is None
    assert store.get_plan(str(outside)) is None
    assert store.get_plan(".monkeybot/plans/escape.md") is None

    # Bounded prompt summary
    summary = PlanStore.format_prompt_summary(active)
    assert ".monkeybot/plans/nested/current.md" in summary
    assert "(1/2 done)" in summary
    assert "Implement core" in summary
    truncated = PlanStore.format_prompt_summary(active, max_chars=40)
    assert len(truncated) == 40
    assert truncated.endswith("…")
