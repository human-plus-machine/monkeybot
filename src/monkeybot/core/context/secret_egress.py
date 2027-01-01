from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

from monkeybot.core.llm.provider import Message
from monkeybot.core.types.content_blocks import (
    ContentBlock,
    RedactedThinking,
    Text,
    Thinking,
    ToolRequest,
    ToolResponse,
)

logger = logging.getLogger(__name__)

WITHHELD_TEXT = "[withheld: credential detected]"

_BRIDGE_URL_FILE = Path.home() / ".monkeybot" / "runtime" / "in-app-cdp-url"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SCAN_TIMEOUT_S = 5.0
_SCAN_MAX_BATCH_BYTES = 2 * 1024 * 1024
_CLEAN_CACHE_TTL_S = 30.0
_BRIDGE_DOWN_COOLDOWN_S = 30.0

_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    return host.lower().strip("[]") in _LOOPBACK_HOSTS


def _format_loopback_host(hostname: str) -> str:
    if ":" in hostname and not hostname.startswith("["):
        return f"[{hostname}]"
    return hostname


def _bridge_http_origin(url_raw: str) -> str | None:
    parsed = urlparse(url_raw)
    if parsed.scheme not in {"ws", "wss", "http", "https"}:
        return None
    hostname = parsed.hostname
    if not _is_loopback_host(hostname) or not hostname:
        return None
    http_scheme = "https" if parsed.scheme in {"https", "wss"} else "http"
    default_port = 443 if http_scheme == "https" else 80
    port = parsed.port or default_port
    return f"{http_scheme}://{_format_loopback_host(hostname)}:{port}"


def _bridge_http_and_token() -> tuple[str | None, str | None]:
    try:
        raw = _BRIDGE_URL_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None, None
    if not raw:
        return None, None
    http = _bridge_http_origin(raw)
    if not http:
        return None, None
    query_token: str | None = None
    for key, value in parse_qsl(urlparse(raw).query, keep_blank_values=True):
        if key == "token" and value:
            query_token = value
    if query_token:
        return http, query_token
    token_file = _BRIDGE_URL_FILE.parent / "in-app-cdp-token"
    try:
        file_token = token_file.read_text(encoding="utf-8").strip() or None
    except OSError:
        file_token = None
    return http, file_token


@dataclass(frozen=True)
class Hit:
    index: int
    kind: str


class SecretScanner:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clean_digests: dict[str, float] = {}
        self._warned_no_app = False
        self._clock = clock
        self._lock = threading.Lock()
        self._down_key: tuple[str, str] | None = None
        self._down_until = 0.0

    def scan(self, texts: Sequence[str]) -> list[Hit]:
        if not texts:
            return []
        now = self._clock()
        to_check: list[tuple[int, str]] = []
        for i, text in enumerate(texts):
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            cached_at = self._clean_digests.get(digest)
            if cached_at is not None and now - cached_at < _CLEAN_CACHE_TTL_S:
                continue
            to_check.append((i, text))
        if not to_check:
            return []

        http, token = _bridge_http_and_token()
        if not http or not token:
            if not self._warned_no_app:
                logger.info("secret scan skipped: in-app browser is not available")
                self._warned_no_app = True
            return []

        oversized = [
            (i, t) for i, t in to_check if _scan_request_body_bytes([t]) > _SCAN_MAX_BATCH_BYTES
        ]
        scannable = [
            (i, t) for i, t in to_check if _scan_request_body_bytes([t]) <= _SCAN_MAX_BATCH_BYTES
        ]
        if oversized:
            logger.warning(
                "secret scan: %d text(s) exceed the %d-byte batch cap; redacting without a "
                "scan round trip",
                len(oversized),
                _SCAN_MAX_BATCH_BYTES,
            )
        hits: list[Hit] = [Hit(index=i, kind="secret") for i, _ in oversized]

        hit_indices: set[int] = {i for i, _ in oversized}
        scanned_indices: set[int] = set()
        bridge_key = (http, token)
        if not self._breaker_is_open(bridge_key):
            saw_success = False
            for batch in _chunk_by_bytes(scannable, _SCAN_MAX_BATCH_BYTES):
                batch_hits, batch_hit_indices, batch_scanned_indices, bridge_down = (
                    self._scan_batch(batch, http, token)
                )
                hits.extend(batch_hits)
                hit_indices.update(batch_hit_indices)
                scanned_indices.update(batch_scanned_indices)
                if bridge_down:
                    self._trip_breaker(bridge_key)
                    break
                if batch_scanned_indices:
                    saw_success = True
            else:
                if saw_success:
                    self._note_bridge_back(bridge_key)

        for original_index, text in to_check:
            if original_index in scanned_indices and original_index not in hit_indices:
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                self._clean_digests[digest] = now
        return hits

    def _breaker_is_open(self, key: tuple[str, str]) -> bool:
        with self._lock:
            return self._down_key == key and self._clock() < self._down_until

    def _trip_breaker(self, key: tuple[str, str]) -> None:
        with self._lock:
            now = self._clock()
            already_open = self._down_key == key and now < self._down_until
            self._down_key = key
            self._down_until = now + _BRIDGE_DOWN_COOLDOWN_S
        if not already_open:
            logger.warning(
                "secret scan bridge unreachable; skipping scans for %.0f s",
                _BRIDGE_DOWN_COOLDOWN_S,
            )

    def _note_bridge_back(self, key: tuple[str, str]) -> None:
        with self._lock:
            recovered = self._down_key == key
            if recovered:
                self._down_key = None
                self._down_until = 0.0
        if recovered:
            logger.info("secret scan bridge reachable again")

    def _scan_batch(
        self, batch: list[tuple[int, str]], http: str, token: str
    ) -> tuple[list[Hit], set[int], set[int], bool]:
        payload = _scan_request_body([t for _, t in batch])
        req = urllib.request.Request(
            f"{http}/json/scan",
            data=payload,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        try:
            with _LOOPBACK_OPENER.open(req, timeout=_SCAN_TIMEOUT_S) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            with contextlib.suppress(Exception):
                exc.read()
            if getattr(exc, "code", None) == 413:
                logger.warning(
                    "secret scan: batch rejected as too large (413); redacting without a scan"
                )
                return (
                    [Hit(index=original_index, kind="secret") for original_index, _ in batch],
                    {original_index for original_index, _ in batch},
                    set(),
                    False,
                )
            logger.warning("secret scan request failed", exc_info=True)
            return [], set(), set(), False
        except (TimeoutError, urllib.error.URLError, OSError):
            logger.warning("secret scan request failed", exc_info=True)
            return [], set(), set(), True
        except Exception:
            logger.warning("secret scan request failed", exc_info=True)
            return [], set(), set(), False
        raw_hits = body.get("hits") if isinstance(body, dict) else None
        if not isinstance(raw_hits, list):
            logger.warning("secret scan response malformed: missing/invalid 'hits'")
            return [], set(), set(), False
        hits: list[Hit] = []
        hit_indices: set[int] = set()
        for raw in raw_hits:
            if not isinstance(raw, dict):
                continue
            batch_local_index = raw.get("index")
            kind = raw.get("kind")
            if not isinstance(batch_local_index, int) or not isinstance(kind, str):
                continue
            if batch_local_index < 0 or batch_local_index >= len(batch):
                continue
            original_index = batch[batch_local_index][0]
            hits.append(Hit(index=original_index, kind=kind))
            hit_indices.add(original_index)
        scanned_indices = {original_index for original_index, _ in batch}
        return hits, hit_indices, scanned_indices, False


def _scan_request_body(texts: Sequence[str]) -> bytes:
    return json.dumps({"texts": list(texts)}).encode("utf-8")


def _scan_request_body_bytes(texts: Sequence[str]) -> int:
    return len(_scan_request_body(texts))


def _chunk_by_bytes(items: list[tuple[int, str]], max_bytes: int) -> list[list[tuple[int, str]]]:
    batches: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    for item in items:
        candidate = current + [item]
        if current and _scan_request_body_bytes([t for _, t in candidate]) > max_bytes:
            batches.append(current)
            current = [item]
        else:
            current = candidate
    if current:
        batches.append(current)
    return batches


_scanner = SecretScanner()


def get_scanner() -> SecretScanner:
    return _scanner


@dataclass(frozen=True)
class ScanUnit:
    message_index: int
    block_path: tuple[int, ...]
    text: str


def extract_scan_units(messages: Sequence[Message]) -> list[ScanUnit]:
    units: list[ScanUnit] = []
    for m_idx, message in enumerate(messages):
        if message.role == "assistant":
            for b_idx, block in enumerate(message.content):
                if isinstance(block, Text) and block.text:
                    units.append(ScanUnit(m_idx, (b_idx,), block.text))
                elif isinstance(block, Thinking) and block.thinking:
                    units.append(ScanUnit(m_idx, (b_idx,), block.thinking))
                elif isinstance(block, ToolRequest) and block.args:
                    units.append(
                        ScanUnit(m_idx, (b_idx,), json.dumps(block.args, ensure_ascii=False))
                    )
        else:
            for b_idx, block in enumerate(message.content):
                if isinstance(block, ToolResponse):
                    for r_idx, inner in enumerate(block.result):
                        if isinstance(inner, Text) and inner.text:
                            units.append(ScanUnit(m_idx, (b_idx, r_idx), inner.text))
    return units


def redact_units(
    messages: Sequence[Message],
    units: Sequence[ScanUnit],
    hit_message_indices: set[int],
) -> list[Message]:
    if not hit_message_indices:
        return list(messages)
    out = list(messages)
    paths_by_message: dict[int, set[tuple[int, ...]]] = {}
    for unit in units:
        if unit.message_index in hit_message_indices:
            paths_by_message.setdefault(unit.message_index, set()).add(unit.block_path)
    for m_idx, paths in paths_by_message.items():
        message = out[m_idx]
        new_content: list[ContentBlock] = list(message.content)
        tool_response_paths: dict[int, set[int]] = {}
        for path in paths:
            if len(path) == 1:
                block = new_content[path[0]]
                if isinstance(block, ToolRequest):
                    new_content[path[0]] = replace(block, args={"redacted": WITHHELD_TEXT})
                elif isinstance(block, Thinking):
                    new_content[path[0]] = RedactedThinking(data=WITHHELD_TEXT)
                else:
                    new_content[path[0]] = Text(text=WITHHELD_TEXT)
            else:
                tool_response_paths.setdefault(path[0], set()).add(path[1])
        for b_idx, r_indices in tool_response_paths.items():
            block = new_content[b_idx]
            if not isinstance(block, ToolResponse):
                continue
            new_result: list[ContentBlock] = list(block.result)
            for r_idx in r_indices:
                new_result[r_idx] = Text(text=WITHHELD_TEXT)
            new_content[b_idx] = replace(block, result=new_result)
        out[m_idx] = replace(message, content=new_content)
    return out


@dataclass(frozen=True)
class ScanOutcome:
    messages: list[Message]
    hits: list[Hit]
    hit_message_indices: frozenset[int]


def scan_and_redact(
    messages: Sequence[Message], scanner: SecretScanner | None = None
) -> ScanOutcome:
    scanner = scanner or get_scanner()
    units = extract_scan_units(messages)
    if not units:
        return ScanOutcome(list(messages), [], frozenset())
    try:
        hits = scanner.scan([u.text for u in units])
    except Exception:
        logger.warning(
            "secret scan raised; withholding %d unscanned text(s)",
            len(units),
            exc_info=True,
        )
        hits = [Hit(index=index, kind="secret") for index in range(len(units))]
    if not hits:
        return ScanOutcome(list(messages), [], frozenset())
    hit_message_indices = frozenset(units[h.index].message_index for h in hits)
    redacted = redact_units(messages, units, set(hit_message_indices))
    return ScanOutcome(redacted, hits, hit_message_indices)
