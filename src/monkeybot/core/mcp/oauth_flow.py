from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import fcntl
import hashlib
import json
import logging
import os
import tempfile
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import httpx
import httpx2

from monkeybot.core.logging_utils import kv
from monkeybot.core.mcp.mcp_client import MCPAuthError

logger = logging.getLogger(__name__)

_ENV_DIR = "MONKEYBOT_MCP_OAUTH_DIR"
_LOGIN_TIMEOUT_S = 180.0
_PROBE_TIMEOUT_S = 8.0
_LEGACY_GRANTS = frozenset({"client_credentials", "password"})
_CALLBACK_PATH = "/callback"
_METADATA_PATH = "/.well-known/oauth-protected-resource"


class TokenLockRegistry:
    def __init__(self) -> None:
        self._locks: dict[Path, asyncio.Lock] = {}

    def for_path(self, path: Path) -> asyncio.Lock:
        key = path.resolve()
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock


_PAGE_OK = b"<html><body><p>You can close this window and return to Spaces.</p></body></html>"
_PAGE_FAIL = (
    b"<html><body><p>Sign-in did not finish. Return to Spaces and try again.</p></body></html>"
)


def oauth_storage_dir() -> Path | None:
    raw = (os.environ.get(_ENV_DIR) or "").strip()
    return Path(raw) if raw else None


def token_filename(url: str) -> str:
    digest = hashlib.sha256(url.strip().encode()).hexdigest()[:32]
    return f"{digest}.json"


def server_uses_browser_oauth(spec: dict[str, Any]) -> bool:
    url = spec.get("url")
    if not isinstance(url, str) or not url.strip():
        return False
    headers = spec.get("headers")
    if isinstance(headers, dict):
        for key in headers:
            if str(key).lower() == "authorization" and str(headers[key]).strip():
                return False
    auth = spec.get("auth")
    if isinstance(auth, dict):
        flow = str(auth.get("flow") or auth.get("grant_type") or "").strip().lower()
        if flow in _LEGACY_GRANTS:
            return False
    return True


def find_auth_error(exc: BaseException) -> MCPAuthError | None:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, MCPAuthError):
            return current
        cause = current.__cause__ or current.__context__
        if cause is not None:
            stack.append(cause)
        nested = getattr(current, "exceptions", None)
        if isinstance(nested, tuple):
            stack.extend(nested)
    return None


class FileTokenStorage:
    def __init__(
        self,
        directory: Path,
        url: str,
        *,
        lock: asyncio.Lock | None = None,
    ) -> None:
        self.directory = directory
        self.url = url.strip()
        self.path = directory / token_filename(self.url)
        self._lock = lock if lock is not None else asyncio.Lock()

    def has_access_token(self) -> bool:
        data = self._read()
        tokens = data.get("tokens") if isinstance(data, dict) else None
        return isinstance(tokens, dict) and bool(str(tokens.get("access_token") or "").strip())

    async def get_tokens(self) -> Any | None:
        from mcp.shared.auth import OAuthToken

        data = self._read()
        raw = data.get("tokens") if isinstance(data, dict) else None
        if not isinstance(raw, dict) or not raw.get("access_token"):
            return None
        return OAuthToken.model_validate(raw)

    async def set_tokens(self, tokens: Any) -> None:
        data = self._read()
        data["server_url"] = self.url
        data["tokens"] = tokens.model_dump(mode="json")
        self._write(data)

    async def get_client_info(self) -> Any | None:
        from mcp.shared.auth import OAuthClientInformationFull

        data = self._read()
        raw = data.get("client_info") if isinstance(data, dict) else None
        if not isinstance(raw, dict) or not raw.get("client_id"):
            return None
        return OAuthClientInformationFull.model_validate(raw)

    async def set_client_info(self, client_info: Any) -> None:
        data = self._read()
        data["server_url"] = self.url
        data["client_info"] = client_info.model_dump(mode="json")
        self._write(data)

    async def save_login(
        self,
        client_info: Any,
        tokens: Any,
        *,
        token_endpoint: str | None,
        resource: str | None,
    ) -> None:
        async with self._locked():
            try:
                data = self._read()
            except MCPAuthError:
                data = {}
            data["server_url"] = self.url
            data["client_info"] = client_info.model_dump(mode="json")
            data["tokens"] = tokens.model_dump(mode="json")
            if token_endpoint:
                data["token_endpoint"] = token_endpoint
            if resource:
                data["resource"] = resource
            self._write(data)

    def remember_refresh_target(self, *, token_endpoint: str | None, resource: str | None) -> None:
        data = self._read()
        if token_endpoint:
            data["token_endpoint"] = token_endpoint
        if resource:
            data["resource"] = resource
        data["server_url"] = self.url
        self._write(data)

    async def refresh_access_token(self, stale_access_token: str | None = None) -> str | None:
        async with self._locked():
            return await self._refresh_locked(stale_access_token)

    async def _refresh_locked(self, stale_access_token: str | None) -> str | None:
        data = self._read()
        raw_tokens = data.get("tokens")
        raw_client = data.get("client_info")
        tokens: dict[str, Any] = raw_tokens if isinstance(raw_tokens, dict) else {}
        client: dict[str, Any] = raw_client if isinstance(raw_client, dict) else {}
        current = str(tokens.get("access_token") or "").strip()
        if stale_access_token and current and current != stale_access_token:
            return current
        refresh = str(tokens.get("refresh_token") or "").strip()
        endpoint = str(data.get("token_endpoint") or "").strip()
        client_id = str(client.get("client_id") or "").strip()
        if not refresh or not endpoint or not client_id:
            return None
        form = {"grant_type": "refresh_token", "refresh_token": refresh}
        request_headers = {"Content-Type": "application/x-www-form-urlencoded"}
        secret = str(client.get("client_secret") or "").strip()
        if secret and client.get("token_endpoint_auth_method") == "client_secret_basic":
            credentials = f"{quote(client_id, safe='')}:{quote(secret, safe='')}"
            request_headers["Authorization"] = (
                "Basic " + base64.b64encode(credentials.encode()).decode()
            )
        else:
            form["client_id"] = client_id
            if secret:
                form["client_secret"] = secret
        resource = str(data.get("resource") or "").strip()
        if resource:
            form["resource"] = resource
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as http:
                response = await http.post(
                    endpoint,
                    data=form,
                    headers=request_headers,
                )
        except httpx.HTTPError as exc:
            raise self._refresh_failed(error=type(exc).__name__) from exc
        if response.status_code != 200:
            raise self._refresh_failed(status=response.status_code)
        try:
            payload = response.json()
        except ValueError as exc:
            raise self._refresh_failed(error="invalid_json") from exc
        if not isinstance(payload, dict) or not payload.get("access_token"):
            raise self._refresh_failed(error="missing_access_token")
        merged = dict(tokens)
        merged.update(payload)
        if "refresh_token" not in payload and refresh:
            merged["refresh_token"] = refresh
        data["tokens"] = merged
        self._write(data)
        return str(payload["access_token"])

    def _refresh_failed(self, **fields: object) -> MCPAuthError:
        logger.warning("mcp oauth refresh failed %s", kv(host=_host_of(self.url), **fields))
        return MCPAuthError(
            "mcp",
            "This tool needs you to sign in.",
            remedy="Use Sign in on the tool in Studio.",
        )

    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"server_url": self.url}
        except json.JSONDecodeError as exc:
            logger.error("mcp oauth token file is corrupt %s", kv(host=_host_of(self.url)))
            raise MCPAuthError(
                "mcp",
                "Saved sign-in data for this tool is unreadable.",
                remedy="Sign out and sign in again.",
            ) from exc
        except OSError as exc:
            logger.error(
                "mcp oauth token file could not be read %s",
                kv(host=_host_of(self.url), error=type(exc).__name__),
            )
            raise
        if not isinstance(raw, dict):
            logger.error("mcp oauth token file is corrupt %s", kv(host=_host_of(self.url)))
            raise MCPAuthError(
                "mcp",
                "Saved sign-in data for this tool is unreadable.",
                remedy="Sign out and sign in again.",
            )
        return raw

    @contextlib.asynccontextmanager
    async def _locked(self) -> AsyncIterator[None]:
        async with self._lock:
            self._ensure_directory()
            with self.path.with_suffix(".lock").open("a+b") as handle:
                await asyncio.to_thread(fcntl.flock, handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _ensure_directory(self) -> None:
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        with contextlib.suppress(OSError):
            self.directory.chmod(0o700)

    def _write(self, data: dict[str, Any]) -> None:
        self._ensure_directory()
        payload = json.dumps(data, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(dir=self.directory, prefix=".", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            tmp.replace(self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise


class StoredBearerAuth(httpx2.Auth):
    requires_response_body = False

    def __init__(self, storage: FileTokenStorage) -> None:
        self.storage = storage

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        tokens = await self.storage.get_tokens()
        sent = tokens.access_token if tokens is not None else None
        if sent:
            request.headers["Authorization"] = f"Bearer {sent}"
        response = yield request
        if response.status_code != 401:
            return
        refreshed = await self.storage.refresh_access_token(stale_access_token=sent)
        if not refreshed:
            raise _needs_sign_in()
        request.headers["Authorization"] = f"Bearer {refreshed}"
        retry = yield request
        if retry.status_code == 401:
            raise _needs_sign_in()


def _needs_sign_in() -> MCPAuthError:
    return MCPAuthError(
        "mcp",
        "This tool needs you to sign in.",
        remedy="Use Sign in on the tool in Studio.",
    )


def oauth_auth_for_connect(
    url: str,
    *,
    lock_registry: TokenLockRegistry | None = None,
) -> StoredBearerAuth | None:
    directory = oauth_storage_dir()
    if directory is None:
        return None
    lock = (
        lock_registry.for_path(directory / token_filename(url.strip()))
        if lock_registry is not None
        else None
    )
    storage = FileTokenStorage(directory, url, lock=lock)
    if not storage.has_access_token():
        return None
    return StoredBearerAuth(storage)


async def looks_like_oauth_challenge(url: str) -> bool:
    headers, body = _initialize_call()
    try:
        async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT_S, follow_redirects=False) as client:
            response = await client.post(url, json=body, headers=headers)
    except httpx.HTTPError:
        return False
    if response.status_code != 401:
        return False
    challenge = response.headers.get("www-authenticate", "")
    lowered = challenge.lower()
    if "bearer" in lowered or "resource_metadata" in lowered:
        return True
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return False
    origin = f"{parsed.scheme}://{parsed.netloc}"
    candidates = [f"{origin}{_METADATA_PATH}"]
    path = parsed.path.rstrip("/")
    if path:
        candidates.insert(0, f"{origin}{_METADATA_PATH}{path}")
    try:
        async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT_S, follow_redirects=True) as client:
            for metadata in candidates:
                if (await client.get(metadata)).status_code == 200:
                    return True
    except httpx.HTTPError:
        return False
    return False


class _LoopbackCallback:
    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self._future: asyncio.Future[tuple[str, str | None]] | None = None

    async def start(self, preferred_port: int | None = None) -> str:
        loop = asyncio.get_running_loop()
        self._future = loop.create_future()
        self._server = None
        if preferred_port:
            try:
                self._server = await asyncio.start_server(self._handle, "127.0.0.1", preferred_port)
            except OSError as exc:
                logger.info(
                    "mcp oauth redirect port unavailable %s",
                    kv(port=preferred_port, error=type(exc).__name__),
                )
        if self._server is None:
            self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        sock = next(iter(self._server.sockets or ()), None)
        if sock is None:
            raise MCPAuthError("mcp", "Could not listen for the sign-in redirect.")
        port = sock.getsockname()[1]
        return f"http://127.0.0.1:{port}{_CALLBACK_PATH}"

    async def wait(self) -> tuple[str, str | None]:
        if self._future is None:
            raise MCPAuthError("mcp", "Sign-in did not start.")
        try:
            return await asyncio.wait_for(self._future, timeout=_LOGIN_TIMEOUT_S)
        except TimeoutError as exc:
            raise MCPAuthError(
                "mcp",
                "Sign-in timed out before the browser finished.",
                remedy="Try Sign in again.",
            ) from exc

    async def close(self) -> None:
        if self._server is None:
            return
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status, page = b"200 OK", _PAGE_FAIL
        try:
            raw = await asyncio.wait_for(reader.read(8192), timeout=5)
            head = raw.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
            target = head.split(" ")[1] if head.startswith("GET ") and " " in head else "/"
            parsed = urlparse(target)
            if parsed.path != _CALLBACK_PATH:
                status, page = b"404 Not Found", b""
                return
            query = parse_qs(parsed.query)
            code = (query.get("code") or [""])[0]
            state_values = query.get("state")
            state = state_values[0] if state_values else None
            error = (query.get("error") or [""])[0]
            if code and not error and self._future is not None and not self._future.done():
                page = _PAGE_OK
                self._future.set_result((code, state))
            elif self._future is not None and not self._future.done():
                self._future.set_exception(
                    MCPAuthError("mcp", error or "The sign-in redirect had no authorization code.")
                )
        except Exception as exc:  # noqa: BLE001 — the browser still needs a page
            if self._future is not None and not self._future.done():
                self._future.set_exception(exc)
        finally:
            body = (
                b"HTTP/1.1 " + status + b"\r\n"
                b"Content-Type: text/html; charset=utf-8\r\n"
                b"Connection: close\r\n\r\n" + page
            )
            writer.write(body)
            await writer.drain()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload), flush=True)


def _oauth_flow_message(exc: BaseException) -> str | None:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        name = current.__class__.__name__
        if name in {"OAuthRegistrationError", "OAuthFlowError"}:
            if name == "OAuthRegistrationError" or "Registration failed" in str(current):
                return (
                    "This server will not register an app automatically. "
                    "Add its OAuth client ID on the tool, then try Sign in again."
                )
            text = str(current).strip()
            return text or "Sign-in did not finish."
        cause = current.__cause__ or current.__context__
        if cause is not None:
            stack.append(cause)
        nested = getattr(current, "exceptions", None)
        if isinstance(nested, tuple):
            stack.extend(item for item in nested if isinstance(item, BaseException))
    return None


_QUIET_SDK_LOGS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "monkeybot_quiet_mcp_sdk_logs",
    default=False,
)


class _QuietMcpLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not _QUIET_SDK_LOGS.get():
            return True
        if record.name == "mcp" or record.name.startswith("mcp."):
            return record.levelno >= logging.CRITICAL
        return True


_QUIET_SDK_LOG_FILTER = _QuietMcpLogFilter()


def _install_quiet_sdk_log_filter() -> None:
    targets: list[logging.Filterer] = [logging.getLogger("mcp")]
    for name, entry in list(logging.Logger.manager.loggerDict.items()):
        if isinstance(entry, logging.Logger) and name.startswith("mcp."):
            targets.append(entry)
    for logger_obj in (logging.getLogger("mcp"), logging.getLogger()):
        targets.extend(logger_obj.handlers)
    for target in targets:
        if _QUIET_SDK_LOG_FILTER not in target.filters:
            target.addFilter(_QUIET_SDK_LOG_FILTER)


@contextlib.contextmanager
def _quiet_sdk_logs() -> Iterator[None]:
    _install_quiet_sdk_log_filter()
    token = _QUIET_SDK_LOGS.set(True)
    try:
        yield
    finally:
        _QUIET_SDK_LOGS.reset(token)


class _StagedTokenStorage:
    def __init__(
        self, storage: FileTokenStorage, client_info: Any | None, *, keep_tokens: bool
    ) -> None:
        self.storage = storage
        self._client_info = client_info
        self._keep_tokens = keep_tokens
        self._tokens: Any | None = None

    @property
    def has_new_tokens(self) -> bool:
        return self._tokens is not None

    async def get_tokens(self) -> Any | None:
        if self._tokens is not None or not self._keep_tokens:
            return self._tokens
        return await self.storage.get_tokens()

    async def set_tokens(self, tokens: Any) -> None:
        self._tokens = tokens

    async def get_client_info(self) -> Any | None:
        return self._client_info

    async def set_client_info(self, client_info: Any) -> None:
        self._client_info = client_info

    async def commit(self, *, token_endpoint: str | None, resource: str | None) -> None:
        if self._tokens is None or self._client_info is None:
            return
        await self.storage.save_login(
            self._client_info,
            self._tokens,
            token_endpoint=token_endpoint,
            resource=resource,
        )


def _preregistered_client(
    redirect_uri: str, client_id: str, client_secret: str | None = None
) -> Any:
    from mcp.shared.auth import OAuthClientInformationFull
    from pydantic import AnyUrl

    secret = (client_secret or "").strip() or None
    return OAuthClientInformationFull(
        client_id=client_id,
        client_secret=secret,
        redirect_uris=[AnyUrl(redirect_uri)],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="client_secret_post" if secret else "none",
        client_name="Spaces",
    )


def _redirect_uris(client_info: Any | None) -> set[str]:
    if client_info is None:
        return set()
    return {str(item) for item in client_info.redirect_uris or ()}


def _stored_redirect_port(client_info: Any | None) -> int | None:
    for uri in sorted(_redirect_uris(client_info)):
        parsed = urlparse(uri)
        if parsed.hostname == "127.0.0.1" and parsed.path == _CALLBACK_PATH and parsed.port:
            return parsed.port
    return None


def _stage_login(
    storage: FileTokenStorage,
    stored_client: Any | None,
    redirect_uri: str,
    client_id: str,
    client_secret: str | None,
) -> _StagedTokenStorage:
    if client_id:
        same_client = stored_client is not None and stored_client.client_id == client_id
        return _StagedTokenStorage(
            storage,
            _preregistered_client(redirect_uri, client_id, client_secret),
            keep_tokens=same_client,
        )
    if redirect_uri in _redirect_uris(stored_client):
        return _StagedTokenStorage(storage, stored_client, keep_tokens=True)
    return _StagedTokenStorage(storage, None, keep_tokens=False)


def _initialize_call() -> tuple[dict[str, str], dict[str, Any]]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "spaces", "version": "0"},
        },
    }
    return headers, body


def _client_metadata(redirect_uri: str) -> Any:
    from mcp.shared.auth import OAuthClientMetadata
    from pydantic import AnyUrl

    return OAuthClientMetadata(
        redirect_uris=[AnyUrl(redirect_uri)],
        client_name="Spaces",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )


async def login_mcp_server(
    url: str,
    storage_dir: Path,
    *,
    open_browser: bool = False,
    client_id: str | None = None,
    client_secret: str | None = None,
    redirect_port: int | None = None,
) -> dict[str, Any]:
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import AuthorizationCodeResult

    cleaned = url.strip()
    if not cleaned:
        raise MCPAuthError("mcp", "This tool has no URL to sign in to.")
    storage = FileTokenStorage(storage_dir, cleaned)
    try:
        stored_client = await storage.get_client_info()
    except MCPAuthError:
        stored_client = None
    loopback = _LoopbackCallback()
    with _quiet_sdk_logs():
        try:
            redirect_uri = await loopback.start(
                redirect_port or _stored_redirect_port(stored_client)
            )
            staged = _stage_login(
                storage,
                stored_client,
                redirect_uri,
                (client_id or "").strip(),
                client_secret,
            )

            async def _wait_auth_code() -> AuthorizationCodeResult:
                code, state = await loopback.wait()
                return AuthorizationCodeResult(code=code, state=state)

            provider = OAuthClientProvider(
                server_url=cleaned,
                client_metadata=_client_metadata(redirect_uri),
                storage=staged,
                redirect_handler=lambda auth_url: _open_authorization(auth_url, open_browser),
                callback_handler=_wait_auth_code,
            )
            response = await _post_initialize(cleaned, provider)
            return await _login_result(staged, provider, response, cleaned)
        finally:
            await loopback.close()


async def _open_authorization(auth_url: str, open_browser: bool) -> None:
    _emit({"url": auth_url})
    if not open_browser:
        return
    import webbrowser

    webbrowser.open(auth_url)


async def _post_initialize(url: str, provider: Any) -> httpx2.Response:
    headers, body = _initialize_call()
    try:
        async with httpx2.AsyncClient(
            auth=provider,
            timeout=httpx2.Timeout(_LOGIN_TIMEOUT_S + 15, connect=20.0),
            follow_redirects=False,
        ) as client:
            return await client.post(url, json=body, headers=headers)
    except Exception as exc:
        message = _oauth_flow_message(exc)
        if message:
            raise MCPAuthError("mcp", message) from exc
        raise


async def _login_result(
    staged: _StagedTokenStorage,
    provider: Any,
    response: httpx2.Response,
    url: str,
) -> dict[str, Any]:
    if response.status_code == 401:
        raise MCPAuthError(
            "mcp",
            "Sign-in did not grant access to this tool.",
            remedy="Try Sign in again.",
        )
    if staged.has_new_tokens:
        meta = provider.context.oauth_metadata
        await staged.commit(
            token_endpoint=str(meta.token_endpoint) if meta is not None else None,
            resource=provider.context.get_resource_url(),
        )
    tokens = await staged.get_tokens()
    signed_in = tokens is not None and bool(tokens.access_token)
    logger.info(
        "mcp oauth sign-in finished %s",
        kv(host=_host_of(url), signed_in=signed_in),
    )
    return {"ok": True, "signed_in": signed_in}


def _host_of(url: str) -> str:
    host = urlparse(url).netloc
    return host or "unknown"
