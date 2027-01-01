from __future__ import annotations


class RealtimeError(Exception):
    client_visible: bool = True
    close_code: int = 1011
    log_level: str = "error"

    def __init__(self, message: str, *, details: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details


class ProviderConnectionError(RealtimeError):
    close_code = 1011


class ProviderStreamError(RealtimeError):
    close_code = 1011


class ClientProtocolError(RealtimeError):
    close_code = 1008
    log_level = "warning"


class AudioFormatError(RealtimeError):
    close_code = 1008


class SubagentDispatchError(RealtimeError):
    client_visible = True
    close_code = 0
    log_level = "warning"


class GatewayInternalError(RealtimeError):
    close_code = 1011


class GuardrailError(RealtimeError):
    close_code = 1001


class ConcurrencyLimitError(RealtimeError):
    close_code = 1013
    log_level = "warning"


class SessionConflictError(RealtimeError):
    close_code = 1008
    log_level = "warning"
