#!/usr/bin/env bash
set -euo pipefail

if [[ $# -eq 0 ]]; then
  exit 0
fi

test_files=()
src_files=()
for path in "$@"; do
  [[ -f "$path" ]] || continue
  [[ "$path" == regression/fixtures/workspaces/* ]] && continue
  [[ "$path" == regression/t5/* ]] && continue
  base="${path##*/}"
  case "$base" in
    test_*.py|*_test.py|conftest.py)
      test_files+=("$path")
      ;;
    *.py)
      src_files+=("$path")
      ;;
  esac
done

if ((${#test_files[@]} > 0)); then
  uv run --no-sync pytest "${test_files[@]}" -q --tb=line --no-header -o addopts= -p pytester -p regression.plugin -p no:deepeval -p no:rerunfailures && exit 0
  code=$?
  [[ $code -eq 5 ]] && exit 0
  exit "$code"
fi

if ((${#src_files[@]} == 0)); then
  exit 0
fi

uv run --no-sync python -m py_compile "${src_files[@]}"

uv run --no-sync python - "${src_files[@]}" <<'PY'
import importlib
import sys
from pathlib import Path

for raw in sys.argv[1:]:
    p = Path(raw)
    if p.parts[:2] == ("src", "monkeybot") and p.suffix == ".py":
        rel = p.relative_to("src").with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts.pop()
        if parts:
            importlib.import_module(".".join(parts))
PY
