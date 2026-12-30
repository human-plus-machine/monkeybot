#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WHEELS="$(mktemp -d "${TMPDIR:-/tmp}/mb-wheels.XXXXXX")"
SMOKE="$(mktemp -d "${TMPDIR:-/tmp}/mb-smoke.XXXXXX")"
TOOL="$(mktemp -d "${TMPDIR:-/tmp}/mb-tool.XXXXXX")"
cleanup() {
  rm -rf "$WHEELS" "$SMOKE" "$TOOL"
}
trap cleanup EXIT

echo "==> Building wheels into $WHEELS"
uv build --out-dir "$WHEELS" "$ROOT"
uv build --out-dir "$WHEELS" "$ROOT/integrations/browser-mcp"
uv build --out-dir "$WHEELS" "$ROOT/cli"
ls -1 "$WHEELS"

CORE_RANGE="$(python3 - "$ROOT/cli/src/monkeybot_cli/compat.py" <<'PY'
import re, sys
from pathlib import Path
text = Path(sys.argv[1]).read_text(encoding="utf-8")
match = re.search(r'^COMPATIBLE_CORE_RANGE\s*=\s*"([^"]+)"', text, re.M)
if not match:
    raise SystemExit("missing COMPATIBLE_CORE_RANGE")
print(match.group(1))
PY
)"

export UV_TOOL_DIR="$TOOL/tools"
export UV_TOOL_BIN_DIR="$TOOL/bin"
export PATH="$UV_TOOL_BIN_DIR:$PATH"
export UV_FIND_LINKS="$WHEELS"
export UV_INDEX_STRATEGY="unsafe-best-match"
unset VIRTUAL_ENV

echo "==> uv tool install monkeybot-cli (isolated tool env)"
uv tool uninstall monkeybot-cli >/dev/null 2>&1 || true
uv tool install --find-links "$WHEELS" --overrides "$ROOT/cli/src/monkeybot_cli/overrides.txt" monkeybot-cli

command -v monkeybot >/dev/null
monkeybot --help >/dev/null

BOT="$SMOKE/bot"
echo "==> monkeybot new --provider fake"
monkeybot new --dest "$BOT" --provider fake --model fake-model --yes

test -f "$BOT/pyproject.toml"
test -f "$BOT/monkeybot_config/monkeybot.yaml"
grep -Fq "$CORE_RANGE" "$BOT/pyproject.toml"
grep -q 'provider: fake' "$BOT/monkeybot_config/monkeybot.yaml"

echo "==> uv sync (agent project, find-links=$WHEELS)"
(
  cd "$BOT"
  uv sync --find-links "$WHEELS"
)

echo "==> monkeybot validate"
monkeybot validate --cwd "$BOT" --json | tee "$SMOKE/validate.json"
python3 -c "import json,sys; d=json.load(open(sys.argv[1])); assert d.get('ok') is True, d" "$SMOKE/validate.json"

echo "==> monkeybot doctor"
monkeybot doctor --cwd "$BOT" --json | tee "$SMOKE/doctor.json"
python3 - <<'PY' "$SMOKE/doctor.json"
import json, sys
d = json.load(open(sys.argv[1]))
assert d.get("ok") is True, d
blob = json.dumps(d)
assert "uv sync --extra" not in blob, blob
creds = next(c for c in d["checks"] if c["id"] == "provider.credentials.present")
assert creds["status"] == "pass", creds
print("doctor ok")
PY

echo "==> monkeybot chat (one fake turn)"
PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
export MONKEYBOT_CHAT_PLAIN=1
export MONKEYBOT_CHAT_NO_ANIMATIONS=1
export PORT
printf 'hello\n/bye\n' | monkeybot chat --cwd "$BOT" --port "$PORT" || {
  echo "chat failed" >&2
  exit 1
}

echo
echo "OK: global CLI smoke passed (tool install -> new -> sync -> validate -> doctor -> chat)"
