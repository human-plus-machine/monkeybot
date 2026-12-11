"""Client error text names the failure kind and never the provider body."""

from __future__ import annotations

import httpx
import pytest
from anthropic import APIStatusError as AnthropicStatusError
from openai import APIStatusError as OpenAIStatusError

from monkeybot.core.runtime.error_text import client_error_text
from monkeybot.core.runtime.preempt import StreamStalledError
from monkeybot.core.runtime.turn_loop import CONTEXT_OVERFLOW_ERROR
from monkeybot.providers._openai_compat import ProviderRateLimitError, ProviderServerError


def _status_error(
    cls: type[BaseException],
    *,
    status: int,
    body: str,
) -> BaseException:
    request = httpx.Request("POST", "https://provider.example/v1/messages")
    response = httpx.Response(status, request=request)
    return cls(body, response=response, body={"error": {"message": body}})


def test_each_failure_kind_uses_a_fixed_sentence() -> None:
    stalled = StreamStalledError(idle_timeout_s=1.0)
    rate = _status_error(OpenAIStatusError, status=429, body="rate body sk-live-rate")
    server = _status_error(AnthropicStatusError, status=529, body="overloaded sk-ant-secret")
    connection = TimeoutError("timed out talking to 10.1.2.3")

    assert client_error_text(stalled, request_id="r1") == (
        "The model provider stopped responding. (ref r1)"
    )
    assert client_error_text(rate, request_id="r1") == (
        "The model provider is rate-limiting requests. Wait a moment and try again. "
        "(HTTP 429, ref r1)"
    )
    assert client_error_text(server, request_id="r1") == (
        "The model provider returned a server error. Try again in a moment. (HTTP 529, ref r1)"
    )
    assert client_error_text(connection, request_id="r1") == (
        "Lost the connection to the model provider. (ref r1)"
    )
    for text in (
        client_error_text(rate, request_id="r1"),
        client_error_text(server, request_id="r1"),
    ):
        assert "sk-live" not in text
        assert "sk-ant" not in text
        assert "body" not in text


def test_auth_and_other_client_errors_drop_the_body() -> None:
    denied = _status_error(AnthropicStatusError, status=401, body="invalid x-api-key sk-ant-xyz")
    rejected = _status_error(OpenAIStatusError, status=400, body="bad schema sk-live-xyz")

    assert client_error_text(denied, request_id="") == (
        "The model provider rejected the credentials. Check the API key. (HTTP 401)"
    )
    assert client_error_text(rejected, request_id="req-9") == (
        "The model provider rejected the request. (HTTP 400, ref req-9)"
    )
    assert "sk-ant" not in client_error_text(denied, request_id="r")
    assert "sk-live" not in client_error_text(rejected, request_id="r")


def test_unknown_failure_names_the_exception_type_only() -> None:
    text = client_error_text(RuntimeError("boom secret"), request_id="r1")
    assert text == "The request failed (RuntimeError). (ref r1)"
    assert "boom" not in text
    assert "secret" not in text


def test_provider_rate_limit_error_passes_through() -> None:
    original = _status_error(OpenAIStatusError, status=429, body="raw quota sk-live-hidden")
    wrapped = ProviderRateLimitError("openai", "gpt", original)
    text = client_error_text(wrapped, request_id="r1")
    assert text == str(wrapped)
    assert "sk-live" not in text
    assert "HTTP 429" not in text


def test_provider_server_error_passes_through() -> None:
    original = _status_error(OpenAIStatusError, status=500, body="raw server sk-live-hidden")
    wrapped = ProviderServerError("openai", "gpt", original)
    assert client_error_text(wrapped, request_id="r1") == str(wrapped)


def test_context_overflow_uses_the_fixed_sentence() -> None:
    exc = RuntimeError("prompt is too long: sk-live-overflow")
    assert client_error_text(exc, request_id="r1") == CONTEXT_OVERFLOW_ERROR
    assert "sk-live" not in client_error_text(exc, request_id="r1")


def _botocore_client_error(
    status: int,
    *,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
) -> BaseException:
    from botocore.exceptions import ClientError

    metadata: dict[str, object] = {"HTTPStatusCode": status}
    if headers is not None:
        metadata["HTTPHeaders"] = headers
    return ClientError(
        {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": metadata,
        },
        "Converse",
    )


def test_botocore_client_errors_keep_the_body_off_the_client() -> None:
    rejected = _botocore_client_error(
        400,
        code="ValidationException",
        message="bad schema sk-live-xyz account 123456789012",
    )
    denied = _botocore_client_error(
        403,
        code="UnrecognizedClientException",
        message="security token invalid ASIA-secret",
    )
    limited = _botocore_client_error(
        429,
        code="ThrottlingException",
        message="slow down sk-live-rate",
        headers={"Retry-After": "8"},
    )
    down = _botocore_client_error(
        503,
        code="ServiceUnavailableException",
        message="unavailable sk-live-down",
    )

    assert client_error_text(rejected, request_id="r1") == (
        "The model provider rejected the request. (HTTP 400, ref r1)"
    )
    assert client_error_text(denied, request_id="r1") == (
        "The model provider rejected the credentials. Check the API key. (HTTP 403, ref r1)"
    )
    assert client_error_text(limited, request_id="r1") == (
        "The model provider is rate-limiting requests. Wait a moment and try again. "
        "(HTTP 429, ref r1)"
    )
    assert client_error_text(down, request_id="r1") == (
        "The model provider returned a server error. Try again in a moment. (HTTP 503, ref r1)"
    )
    for exc in (rejected, denied, limited, down):
        text = client_error_text(exc, request_id="r1")
        assert "sk-live" not in text
        assert "ASIA" not in text
        assert "123456789012" not in text
        assert "schema" not in text


def test_botocore_credential_exceptions_use_the_credentials_sentence() -> None:
    from botocore.exceptions import (
        CredentialRetrievalError,
        NoCredentialsError,
        SSOTokenLoadError,
        TokenRetrievalError,
        UnauthorizedSSOTokenError,
    )

    cases = (
        NoCredentialsError(),
        UnauthorizedSSOTokenError(),
        TokenRetrievalError(provider="sso", error_msg="token sk-live-sso arn:aws:iam::1:role/x"),
        SSOTokenLoadError(error_msg="cache sk-live-cache"),
        CredentialRetrievalError(provider="sso", error_msg="expired ASIA-token"),
        RuntimeError("could not resolve credentials from session: arn:aws:iam::9:role/y"),
    )
    for exc in cases:
        text = client_error_text(exc, request_id="r1")
        assert text == ("The model provider rejected the credentials. Check the API key. (ref r1)")
        assert "sk-live" not in text
        assert "ASIA" not in text
        assert "arn:aws" not in text
        assert "expired" not in text


def test_missing_status_and_request_id_add_no_suffix() -> None:
    assert client_error_text(TimeoutError(), request_id="") == (
        "Lost the connection to the model provider."
    )


@pytest.mark.parametrize(
    ("status", "fragment"),
    [(401, "credentials"), (403, "credentials"), (422, "rejected the request")],
)
def test_client_statuses(status: int, fragment: str) -> None:
    exc = _status_error(OpenAIStatusError, status=status, body="secret-body")
    text = client_error_text(exc, request_id="r1")
    assert fragment in text
    assert f"HTTP {status}" in text
    assert "secret-body" not in text
