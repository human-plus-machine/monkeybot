from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from monkeybot_cli.commands.chat import (
    _cleanup_gateway_log,
    _plain_chat_session,
    _resolve_continue_session_id,
    _SpawnedGateway,
    run_chat,
)
from monkeybot_cli.main import build_parser


def _client_with_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    real_client = httpx.Client

    def fake_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("monkeybot_cli.commands.chat.httpx.Client", fake_client)


def test_continue_flag_sets_resume_last() -> None:
    args = build_parser().parse_args(["chat", "--continue"])
    assert args.resume_last is True
    assert args.session is None


def test_continue_short_flag_sets_resume_last() -> None:
    args = build_parser().parse_args(["chat", "-c"])
    assert args.resume_last is True


def test_continue_and_session_flag_coexist() -> None:
    args = build_parser().parse_args(["chat", "--session", "abc", "-c"])
    assert args.session == "abc"
    assert args.resume_last is True


def test_resolve_continue_session_id_returns_newest(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/chat-history"
        assert request.url.params["limit"] == "1"
        return httpx.Response(
            200,
            json={
                "threads": [
                    {
                        "session_id": "newest-session",
                        "last_message_at": 2,
                        "message_count": 3,
                        "preview": "hi",
                    }
                ]
            },
        )

    _client_with_transport(monkeypatch, handler)
    assert _resolve_continue_session_id("http://127.0.0.1:8080") == "newest-session"


def test_resolve_continue_session_id_empty_history(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"threads": []})

    _client_with_transport(monkeypatch, handler)
    assert _resolve_continue_session_id("http://127.0.0.1:8080") is None


def test_resolve_continue_session_id_http_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "unavailable"})

    _client_with_transport(monkeypatch, handler)
    assert _resolve_continue_session_id("http://127.0.0.1:8080") is None
    assert "starting a new session" in capsys.readouterr().err


def test_resolve_continue_session_id_malformed_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json {{{")

    _client_with_transport(monkeypatch, handler)
    assert _resolve_continue_session_id("http://127.0.0.1:8080") is None
    assert "starting a new session" in capsys.readouterr().err


@pytest.mark.parametrize(
    "body",
    [
        [1, 2, 3],
        "just a string",
        {"threads": "not-a-list"},
        {"threads": ["not-a-dict"]},
        {"threads": None},
    ],
)
def test_resolve_continue_session_id_invalid_threads_shape(
    monkeypatch: pytest.MonkeyPatch, body: object
) -> None:

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    _client_with_transport(monkeypatch, handler)
    assert _resolve_continue_session_id("http://127.0.0.1:8080") is None


def test_run_chat_continue_resolves_and_sets_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "monkeybot_cli.commands.chat._resolve_continue_session_id",
        lambda base: "resolved-session-id",
    )
    args = build_parser().parse_args(["chat", "--url", "http://127.0.0.1:65001", "--continue"])
    run_chat(args)
    assert args.session == "resolved-session-id"
    assert "Continuing session resolved" in capsys.readouterr().out


def test_run_chat_continue_with_explicit_session_prefers_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    resolve_mock = MagicMock()
    monkeypatch.setattr("monkeybot_cli.commands.chat._resolve_continue_session_id", resolve_mock)
    args = build_parser().parse_args(
        ["chat", "--url", "http://127.0.0.1:65001", "--session", "explicit-id", "--continue"]
    )
    run_chat(args)
    assert args.session == "explicit-id"
    resolve_mock.assert_not_called()
    assert "ignoring --continue" in capsys.readouterr().out


def test_bye_prints_continue_hint_in_plain_path(capsys: pytest.CaptureFixture[str]) -> None:
    args = MagicMock(
        model_provider=None,
        model_name=None,
        show_thinking=False,
        verbose=False,
        usage=False,
        session=None,
    )

    async def fake_get(url: str) -> httpx.Response:
        return httpx.Response(200, request=httpx.Request("GET", url))

    async def fake_post(url: str, json: object) -> httpx.Response:
        request = httpx.Request("POST", url, json=json)
        return httpx.Response(201, request=request, json={"session_id": "sess-1"})

    mock_client = AsyncMock()
    mock_client.get = fake_get
    mock_client.post = fake_post
    mock_client.aclose = AsyncMock()

    read_lines = iter(["/bye"])

    async def fake_read_line(prompt: str, interrupt: asyncio.Event, **kwargs: object) -> str | None:
        return next(read_lines)

    with (
        patch("monkeybot_cli.chat_session.httpx.AsyncClient", return_value=mock_client),
        patch("monkeybot_cli.commands.chat._read_line", fake_read_line),
    ):
        code = asyncio.run(
            _plain_chat_session(args, "http://localhost:8080", spawned_gateway=False)
        )

    assert code == 0
    out = capsys.readouterr().out
    assert "Goodbye" in out
    assert "monkeybot chat --continue" in out


def test_run_chat_stops_gateway_and_cleans_log_when_continue_resolution_raises(
    tmp_path: Path,
) -> None:
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    cfg_path = cfg_dir / "monkeybot.yaml"
    cfg_path.write_text(
        "model:\n  provider: gemini\n  name: test\nruntime:\n  port: 18080\n",
        encoding="utf-8",
    )
    proc = MagicMock()
    proc.pid = 42
    proc.poll.return_value = None
    log_path = tmp_path / "gateway.log"
    log_path.write_text("gateway log\n", encoding="utf-8")
    log_file = log_path.open("r+", encoding="utf-8")
    spawned = _SpawnedGateway(proc=proc, log_path=log_path, log_file=log_file)

    args = build_parser().parse_args(["chat", "--cwd", str(tmp_path), "--continue"])
    with (
        patch("monkeybot_cli.commands.chat.resolve_config", return_value=cfg_path),
        patch("monkeybot_cli.commands.chat.resolve_agent_root", return_value=tmp_path),
        patch("monkeybot_cli.commands.chat.load_agent_dotenv", return_value=None),
        patch("monkeybot_cli.commands.chat._occupied_gateway_message", return_value=None),
        patch("monkeybot_cli.commands.chat.is_sandbox_enabled", return_value=False),
        patch("monkeybot_cli.commands.chat._spawn_gateway", return_value=spawned),
        patch("monkeybot_cli.commands.chat._wait_for_health", return_value=True),
        patch(
            "monkeybot_cli.commands.chat._resolve_continue_session_id",
            side_effect=RuntimeError("boom"),
        ),
        patch("monkeybot_cli.commands.chat.stop_process_group") as stop_mock,
        patch(
            "monkeybot_cli.commands.chat._cleanup_gateway_log",
            wraps=_cleanup_gateway_log,
        ) as cleanup_mock,
        pytest.raises(RuntimeError, match="boom"),
    ):
        run_chat(args)

    stop_mock.assert_called_once_with(proc)
    cleanup_mock.assert_called_once_with(spawned)
    assert not log_path.exists()
