#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"

if_needed=0
if [[ "${1:-}" == "--if-needed" ]]; then
  if_needed=1
fi

unset $(git rev-parse --local-env-vars)

git_dir="$(git rev-parse --git-dir)"
stamp_file="$git_dir/ci-stamp"

compute_ci_stamp() {
  python3 - <<'PY'
import hashlib
import subprocess
import sys

IGNORED_EXACT = {
    "AGENTS.md",
    "BACKLOG.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "README.md",
}
IGNORED_PREFIXES = ("docs/",)


def is_ignored(path: str) -> bool:
    return path in IGNORED_EXACT or path.startswith(IGNORED_PREFIXES)


def clean_for_code() -> bool:
    status = subprocess.check_output(
        ["git", "status", "--porcelain", "-z", "--untracked-files=normal"],
        text=False,
    )
    entries = status.split(b"\x00")
    i = 0
    while i < len(entries):
        raw = entries[i]
        i += 1
        if not raw:
            continue
        code = raw[:2].decode("utf-8", errors="replace")
        path = raw[3:].decode("utf-8", errors="replace")
        if code.startswith("R") or code.startswith("C"):
            if i < len(entries):
                orig = entries[i].decode("utf-8", errors="replace")
                i += 1
                if not is_ignored(orig):
                    return False
        if not is_ignored(path):
            return False
    return True


if not clean_for_code():
    sys.exit(1)

tree_listing = subprocess.check_output(["git", "ls-tree", "-r", "HEAD"], text=True)
digest = hashlib.sha256()
for line in tree_listing.splitlines():
    meta, _, path = line.partition("\t")
    if not path or is_ignored(path):
        continue
    digest.update(f"{meta}\t{path}\n".encode("utf-8"))
print(digest.hexdigest())
PY
}

current_stamp=""
if current_stamp="$(compute_ci_stamp 2>/dev/null)"; then
  if [[ "$if_needed" -eq 1 && -f "$stamp_file" && "$(<"$stamp_file")" == "$current_stamp" ]]; then
    echo "Local CI already passed for code tree ${current_stamp:0:12}"
    exit 0
  fi
fi

missing=()
command -v rg >/dev/null 2>&1 || missing+=(ripgrep)
command -v gh >/dev/null 2>&1 || missing+=(gh)
if ((${#missing[@]} > 0)); then
  echo "Local CI needs: ${missing[*]}. Install with: brew install ${missing[*]}" >&2
  exit 1
fi

export CI=true
export MONKEYBOT_TEST_TRIGGER=pre-push
export MONKEYBOT_TEST_RUN_GROUP="pre-push-$(date -u +%Y%m%dT%H%M%SZ)"

work_tmp="$(mktemp -d)"
locks_backed_up=0
cleanup_tmp() {
  if [[ "$locks_backed_up" -eq 1 && -d "$work_tmp/locks" ]]; then
    cp "$work_tmp/locks/root.lock" uv.lock
    cp "$work_tmp/locks/cli.lock" cli/uv.lock
    cp "$work_tmp/locks/browser.lock" integrations/browser-mcp/uv.lock
  fi
  rm -rf "$work_tmp"
}
trap cleanup_tmp EXIT

sync_with_fallback() {
  local dir="$1"
  shift
  if (cd "$dir" && uv sync --frozen "$@" >/dev/null 2>&1); then
    return 0
  fi
  if [[ "$locks_backed_up" -eq 0 ]]; then
    mkdir -p "$work_tmp/locks"
    cp uv.lock "$work_tmp/locks/root.lock"
    cp cli/uv.lock "$work_tmp/locks/cli.lock"
    cp integrations/browser-mcp/uv.lock "$work_tmp/locks/browser.lock"
    locks_backed_up=1
  fi
  (cd "$dir" && uv sync "$@")
}

sync_with_fallback "$root" --extra claude --extra vertex-claude --extra bedrock --extra firestore --extra evals

uv run ruff format --check . >"$work_tmp/ruff.log" 2>&1 &
pid_ruff=$!
uv run mypy src/monkeybot testkit >"$work_tmp/mypy.log" 2>&1 &
pid_mypy=$!
uv run python -m regression.t3.tools.check_staleness >"$work_tmp/stale.log" 2>&1 &
pid_stale=$!

static_failed=0
for pair in "ruff:$pid_ruff:$work_tmp/ruff.log" "mypy:$pid_mypy:$work_tmp/mypy.log" "staleness:$pid_stale:$work_tmp/stale.log"; do
  IFS=: read -r label pid logfile <<<"$pair"
  if ! wait "$pid"; then
    echo "=== $label failed ===" >&2
    cat "$logfile" >&2
    static_failed=1
  elif [[ -s "$logfile" ]]; then
    cat "$logfile"
  fi
done
if [[ "$static_failed" -ne 0 ]]; then
  exit 1
fi

uv run pytest tests regression -m "t1 or t2 or t3" -q -n auto
if [[ "${CI_PHASE5:-}" == "1" ]]; then
  uv run pytest regression/t5 --live -q
fi

sync_with_fallback "$root/cli"
sync_with_fallback "$root/integrations/browser-mcp" --dev

(
  cd cli
  PYTHONPATH="$root" uv run pytest -q -p testkit.failure_ledger --ledger-dir "$root/test-runs"
) >"$work_tmp/cli.log" 2>&1 &
pid_cli=$!

(
  cd integrations/browser-mcp
  PYTHONPATH="$root" uv run pytest -q -o addopts= -p testkit.failure_ledger --ledger-dir "$root/test-runs"
) >"$work_tmp/browser.log" 2>&1 &
pid_browser=$!

sub_failed=0
for pair in "cli:$pid_cli:$work_tmp/cli.log" "browser-mcp:$pid_browser:$work_tmp/browser.log"; do
  IFS=: read -r label pid logfile <<<"$pair"
  if ! wait "$pid"; then
    echo "=== $label pytest failed ===" >&2
    cat "$logfile" >&2
    sub_failed=1
  else
    cat "$logfile"
  fi
done
if [[ "$sub_failed" -ne 0 ]]; then
  exit 1
fi

if [[ "$locks_backed_up" -eq 1 ]]; then
  cp "$work_tmp/locks/root.lock" uv.lock
  cp "$work_tmp/locks/cli.lock" cli/uv.lock
  cp "$work_tmp/locks/browser.lock" integrations/browser-mcp/uv.lock
  locks_backed_up=0
fi

if post_stamp="$(compute_ci_stamp 2>/dev/null)"; then
  printf '%s\n' "$post_stamp" >"$stamp_file"
fi
