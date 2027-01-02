from __future__ import annotations

import argparse
import importlib
import sys

from monkeybot_cli.runtime_python import RuntimeUpgradeError, report_runtime_upgrade_error

_COMMANDS: tuple[tuple[str, str, str], ...] = (
    (
        "new",
        "monkeybot_cli.commands.new",
        "Scaffold monkeybot_config/, workspace dirs, and agent pyproject.toml",
    ),
    (
        "refresh",
        "monkeybot_cli.commands.refresh",
        "Update an existing agent's packaged YAML defaults without overwriting "
        "persona, MCP, or model settings",
    ),
    (
        "migrate",
        "monkeybot_cli.commands.migrate",
        "Run explicit on-disk layout, embedding, and session-directory migrations",
    ),
    ("validate", "monkeybot_cli.commands.validate", "Validate monkeybot.yaml and related files"),
    (
        "doctor",
        "monkeybot_cli.commands.doctor",
        "Check environment readiness for running the agent",
    ),
    ("run", "monkeybot_cli.commands.run_cmd", "Start the monkeybot SSE gateway"),
    (
        "chat",
        "monkeybot_cli.commands.chat",
        "Talk to the agent (starts the gateway automatically from the current dir)",
    ),
    (
        "talk",
        "monkeybot_cli.commands.talk",
        "Talk with a realtime agent (WebSocket; audio by default)",
    ),
    ("loop", "monkeybot_cli.commands.loop", "Manage prompt-first scheduled agent loops"),
    (
        "trace",
        "monkeybot_cli.commands.trace",
        "List and digest session transcripts for debugging and retros",
    ),
    (
        "mcp-login",
        "monkeybot_cli.commands.mcp_login",
        "Sign in to a remote MCP server in the browser",
    ),
)

_COMMAND_MODULES = {name: module for name, module, _help in _COMMANDS}


def _peek_command(argv: list[str]) -> str | None:
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--json":
            i += 1
            continue
        if arg in ("-h", "--help"):
            return None
        if arg.startswith("-"):
            i += 1
            continue
        return arg
    return None


def _register_command(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    name: str,
    *,
    eager: bool,
) -> None:
    module_name = _COMMAND_MODULES[name]
    help_text = next(text for cmd, _mod, text in _COMMANDS if cmd == name)
    if eager:
        importlib.import_module(module_name).register(subparsers)
        return
    subparsers.add_parser(name, help=help_text)


def build_parser(
    argv: list[str] | None = None,
    *,
    eager: bool = False,
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="monkeybot",
        description="Create, configure, validate, and chat with monkeybot agents.",
    )
    parser.add_argument("--json", action="store_true", help="JSON output (validate/doctor)")
    sub = parser.add_subparsers(dest="command", required=True)
    selected = None if eager or argv is None else _peek_command(argv)
    load_all = eager or argv is None or selected is None or selected not in _COMMAND_MODULES
    for name, _module, _help in _COMMANDS:
        _register_command(sub, name, eager=load_all or name == selected)
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    args = build_parser(argv).parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except RuntimeUpgradeError as exc:
        return report_runtime_upgrade_error(exc)


if __name__ == "__main__":
    raise SystemExit(main())
