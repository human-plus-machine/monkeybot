from __future__ import annotations

import os

GIT_REPO_ENV_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
    }
)


def sanitized_git_env(*, optional_locks: bool = True, c_locale: bool = True) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in GIT_REPO_ENV_VARS}
    if optional_locks:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    if c_locale:
        env["LC_ALL"] = "C"
    return env
