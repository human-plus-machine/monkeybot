#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"

mode="full"
if_needed=0
dry_run=0
base_ref="origin/develop"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode=full) mode="full" ;;
    --mode=pr) mode="pr" ;;
    --if-needed) if_needed=1 ;;
    --dry-run) dry_run=1 ;;
    --base=*) base_ref="${1#--base=}" ;;
    *)
      echo "usage: bash scripts/ci-local.sh [--mode=full|pr] [--if-needed] [--dry-run] [--base=<ref>]" >&2
      exit 2
      ;;
  esac
  shift
done

unset $(git rev-parse --local-env-vars)

git_dir="$(git rev-parse --git-dir)"
stamp_full_file="$git_dir/ci-stamp"
stamp_pr_file="$git_dir/ci-stamp-pr"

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

merge_base=""
if [[ "$mode" == "pr" ]]; then
  merge_base="$(git merge-base "$base_ref" HEAD 2>/dev/null || echo "")"
fi

current_stamp=""
if current_stamp="$(compute_ci_stamp 2>/dev/null)"; then
  if [[ "$if_needed" -eq 1 && -f "$stamp_full_file" && "$(<"$stamp_full_file")" == "$current_stamp" ]]; then
    echo "Local CI (full) already passed for code tree ${current_stamp:0:12}"
    if [[ "$dry_run" -eq 0 ]]; then exit 0; fi
  fi
  if [[ "$mode" == "pr" && "$if_needed" -eq 1 && -n "$merge_base" && -f "$stamp_pr_file" && "$(<"$stamp_pr_file")" == "$current_stamp $merge_base" ]]; then
    echo "Local CI (pr) already passed for code tree ${current_stamp:0:12} (base ${merge_base:0:10})"
    if [[ "$dry_run" -eq 0 ]]; then exit 0; fi
  fi
fi

plan_json=""
if [[ "$mode" == "pr" ]]; then
  plan_json="$(python3 - "$merge_base" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

merge_base = sys.argv[1]
IGNORED_EXACT = {
    "AGENTS.md",
    "BACKLOG.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "README.md",
}
IGNORED_PREFIXES = ("docs/", ".github/", ".cursor/")
GLOBAL_FILES = {
    ".comment-ratchet.json",
    "pyproject.toml",
    "uv.lock",
    "pytest.ini",
    "conftest.py",
    "scripts/check_comments.py",
    "scripts/ci-local.sh",
    "src/monkeybot/__init__.py",
}


def run_lines(cmd: list[str]) -> list[str]:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


changed: set[str] = set()
if merge_base:
    changed.update(run_lines(["git", "diff", "--name-only", f"{merge_base}...HEAD"]))
changed.update(run_lines(["git", "diff", "--name-only"]))
changed.update(run_lines(["git", "diff", "--cached", "--name-only"]))
changed.update(run_lines(["git", "ls-files", "--others", "--exclude-standard"]))

relevant = sorted(
    p for p in changed if p not in IGNORED_EXACT and not p.startswith(IGNORED_PREFIXES)
)

escalated = False
if not merge_base or any(p in GLOBAL_FILES for p in relevant):
    escalated = True

run_mypy = escalated
run_staleness = escalated
run_cli = escalated
run_browser = escalated
run_core_full = escalated
core_targets: list[str] = []

if not escalated:
    core_set: set[str] = set()
    for p in relevant:
        if p.startswith("integrations/browser-mcp/"):
            run_browser = True
        elif p.startswith("cli/"):
            run_cli = True
        elif p == "scripts/release.py":
            core_set.add("tests/unit/packaging/test_release_script.py")
        elif p.startswith("testkit/"):
            run_mypy = True
            core_set.add("tests/unit/testkit")
        elif p.startswith("src/monkeybot/"):
            run_mypy = True
            run_staleness = True
            parts = Path(p).parts
            subpkg = parts[2] if len(parts) > 3 else ""
            if subpkg == "core":
                core_set.add("tests/unit/core")
                core_set.add("tests/contracts")
            elif subpkg == "gateway":
                core_set.add("tests/unit/gateway")
                core_set.add("tests/contracts/test_route_table.py")
                core_set.add("tests/contracts/test_sse_schema.py")
                for swarm_t in sorted(Path("tests/unit").glob("test_swarm_*.py")):
                    core_set.add(str(swarm_t))
            elif subpkg == "subagents":
                core_set.add("tests/unit/core")
                for swarm_t in sorted(Path("tests/unit").glob("test_swarm_*.py")):
                    core_set.add(str(swarm_t))
            elif subpkg == "scaffold":
                core_set.add("tests/contracts/test_scaffold_reexports.py")
                run_cli = True
            elif subpkg and Path("tests/unit", subpkg).is_dir():
                core_set.add(f"tests/unit/{subpkg}")
            else:
                core_set.add("tests/unit")
        elif p.startswith(("tests/", "regression/")):
            if p.startswith("regression/"):
                run_staleness = True
            if Path(p).is_file() and p.endswith(".py") and not p.startswith("regression/fixtures/workspaces/"):
                base = Path(p).name
                if base.startswith("test_") or base.endswith("_test.py"):
                    core_set.add(p)
                elif p.startswith("tests/unit/"):
                    core_set.add(str(Path(p).parent))
                elif p.startswith("tests/contracts/"):
                    core_set.add("tests/contracts")
                else:
                    run_core_full = True
    core_targets = sorted(t for t in core_set if Path(t).exists())

print(
    json.dumps(
        {
            "changed": relevant,
            "escalated": escalated,
            "run_mypy": run_mypy,
            "run_staleness": run_staleness,
            "run_cli": run_cli,
            "run_browser": run_browser,
            "run_core_full": run_core_full,
            "core_targets": core_targets,
        }
    )
)
PY
)"
else
  plan_json='{"changed":[],"escalated":true,"run_mypy":true,"run_staleness":true,"run_cli":true,"run_browser":true,"run_core_full":true,"core_targets":[]}'
fi

read_plan() {
  printf '%s' "$plan_json" | python3 -c '
import json, sys
data = json.load(sys.stdin)
val = data[sys.argv[1]]
if isinstance(val, bool):
    print("1" if val else "0")
elif isinstance(val, list):
    for item in val:
        print(item)
else:
    print(val)
' "$1"
}

escalated="$(read_plan escalated)"
run_mypy="$(read_plan run_mypy)"
run_staleness="$(read_plan run_staleness)"
run_cli="$(read_plan run_cli)"
run_browser="$(read_plan run_browser)"
run_core_full="$(read_plan run_core_full)"
core_targets=()
while IFS= read -r target; do
  [[ -n "$target" ]] && core_targets+=("$target")
done < <(read_plan core_targets)

if [[ "$dry_run" -eq 1 ]]; then
  echo "ci-local: mode=$mode escalated=$escalated mypy=$run_mypy staleness=$run_staleness core_full=$run_core_full cli=$run_cli browser=$run_browser"
  if ((${#core_targets[@]} > 0)); then
    echo "core_targets: ${core_targets[*]}"
  fi
  exit 0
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

sync_if_changed() {
  local dir="$1"
  local stamp_name="$2"
  shift 2
  local lock="$dir/uv.lock"
  local venv="$dir/.venv"
  local hash_file="$venv/$stamp_name"
  local cur_hash=""
  if [[ -f "$lock" ]]; then
    cur_hash="$(shasum -a 256 "$lock" | awk '{print $1}')"
  fi
  if [[ -d "$venv" && -n "$cur_hash" && -f "$hash_file" && "$(<"$hash_file")" == "$cur_hash" ]]; then
    return 0
  fi
  if (cd "$dir" && uv sync --frozen "$@" >/dev/null 2>&1); then
    [[ -d "$venv" && -n "$cur_hash" ]] && printf '%s\n' "$cur_hash" >"$hash_file"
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
  if [[ -d "$venv" && -n "$cur_hash" ]]; then
    printf '%s\n' "$cur_hash" >"$hash_file"
  fi
}

if [[ "$run_core_full" -eq 1 || "$run_mypy" -eq 1 || "$run_staleness" -eq 1 || ${#core_targets[@]} -gt 0 ]]; then
  sync_if_changed "$root" ".ci-root-lock.sha256" --extra claude --extra vertex-claude --extra bedrock --extra firestore --extra evals
fi

static_pairs=()
uv run --no-sync ruff format --check . >"$work_tmp/ruff.log" 2>&1 &
static_pairs+=("ruff:$!:$work_tmp/ruff.log")

uv run --no-sync python scripts/check_comments.py >"$work_tmp/comments.log" 2>&1 &
static_pairs+=("comments:$!:$work_tmp/comments.log")

if [[ "$run_mypy" -eq 1 ]]; then
  uv run --no-sync mypy src/monkeybot testkit >"$work_tmp/mypy.log" 2>&1 &
  static_pairs+=("mypy:$!:$work_tmp/mypy.log")
fi

if [[ "$run_staleness" -eq 1 ]]; then
  uv run --no-sync python -m regression.t3.tools.check_staleness >"$work_tmp/stale.log" 2>&1 &
  static_pairs+=("staleness:$!:$work_tmp/stale.log")
fi

static_failed=0
for pair in "${static_pairs[@]}"; do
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

if [[ "$run_core_full" -eq 1 ]]; then
  uv run --no-sync pytest tests regression -m "t1 or t2 or t3" -q -n auto
  if [[ "${CI_PHASE5:-}" == "1" ]]; then
    uv run --no-sync pytest regression/t5 --live -q
  fi
elif ((${#core_targets[@]} > 0)); then
  uv run --no-sync pytest "${core_targets[@]}" -q -n auto
fi

sub_pairs=()
if [[ "$run_cli" -eq 1 ]]; then
  sync_if_changed "$root/cli" ".ci-cli-lock.sha256"
  (
    cd cli
    PYTHONPATH="$root" uv run --no-sync pytest -q -p testkit.failure_ledger --ledger-dir "$root/test-runs"
  ) >"$work_tmp/cli.log" 2>&1 &
  sub_pairs+=("cli:$!:$work_tmp/cli.log")
fi

if [[ "$run_browser" -eq 1 ]]; then
  sync_if_changed "$root/integrations/browser-mcp" ".ci-browser-lock.sha256" --dev
  (
    cd integrations/browser-mcp
    PYTHONPATH="$root" uv run --no-sync pytest -q -o addopts= -p no:rerunfailures -p testkit.failure_ledger --ledger-dir "$root/test-runs"
  ) >"$work_tmp/browser.log" 2>&1 &
  sub_pairs+=("browser-mcp:$!:$work_tmp/browser.log")
fi

if ((${#sub_pairs[@]} > 0)); then
  sub_failed=0
  for pair in "${sub_pairs[@]}"; do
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
fi

if [[ "$locks_backed_up" -eq 1 ]]; then
  cp "$work_tmp/locks/root.lock" uv.lock
  cp "$work_tmp/locks/cli.lock" cli/uv.lock
  cp "$work_tmp/locks/browser.lock" integrations/browser-mcp/uv.lock
  locks_backed_up=0
fi

if post_stamp="$(compute_ci_stamp 2>/dev/null)"; then
  if [[ "$mode" == "full" || "$escalated" -eq 1 ]]; then
    printf '%s\n' "$post_stamp" >"$stamp_full_file"
  fi
  if [[ -n "$merge_base" ]]; then
    printf '%s %s\n' "$post_stamp" "$merge_base" >"$stamp_pr_file"
  fi
fi
