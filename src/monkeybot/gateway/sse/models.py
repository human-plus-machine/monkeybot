"""
Pydantic models and API errors for the v2 SSE gateway.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from monkeybot.core.path_safety import validate_session_id_component


class ErrorBody(BaseModel):
    """Error payload matching design contract 1b."""

    code: str
    message: str
    request_id: str


class ErrorEnvelope(BaseModel):
    """Top-level error response `{ \"error\": ... }`."""

    error: ErrorBody


class RevertChangesRequest(BaseModel):
    """POST /sessions/{id}/changes/revert body."""

    change_ids: list[str] | None = None
    request_id: str | None = None
    force: bool = False


class APIError(Exception):
    """Raised for API failures; maps to JSON error envelope via exception handler."""

    def __init__(self, status_code: int, code: str, message: str, request_id: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.request_id = request_id


class CreateSessionRequest(BaseModel):
    """POST /sessions body."""

    session_id: str | None = Field(
        default=None,
        max_length=128,
        description="Client id; server generates UUID when omitted.",
    )
    agent_md: str | None = Field(default=None, description="Optional AGENT.md path override.")
    model_provider: str | None = Field(
        default=None,
        description="Canonical or alias provider id (e.g. 'openai', 'gemini', 'vertex-claude'). None → server env default.",
    )
    model_name: str | None = Field(
        default=None,
        max_length=200,
        description="Model id for the chosen provider. None → server env default.",
    )
    mode: str | None = Field(
        default=None,
        max_length=64,
        description="Initial session operating mode from monkeybot.yaml modes.definitions.",
    )
    workspace_root: str | None = Field(
        default=None,
        max_length=2048,
    )

    @field_validator("session_id")
    @classmethod
    def _reject_unsafe_session_id(cls, value: str | None) -> str | None:
        if value is None:
            return value
        return validate_session_id_component(value)


class CreateSessionResponse(BaseModel):
    """POST /sessions response (201)."""

    session_id: str
    created_at: int = Field(..., description="Unix time in milliseconds.")


class WarmPrefixRequest(BaseModel):
    """POST /api/warm-prefix body."""

    session_id: str | None = Field(default=None, max_length=128)


class WarmPrefixResponse(BaseModel):
    """POST /api/warm-prefix response (202)."""

    scheduled: bool


class DeleteSessionResponse(BaseModel):
    """DELETE /sessions/{id} response (200)."""

    deleted: bool
    transcript_dir: str | None = Field(
        default=None,
        description="Absolute path to the session transcript folder when capture was enabled.",
    )


class ReplyBodyFields(BaseModel):
    """Shared ``message`` / ``content`` fields for reply, steer, and queue."""

    message: str | None = Field(default=None, max_length=32000)
    content: list[dict[str, Any]] | None = None


class ReplyRequest(ReplyBodyFields):
    """POST /sessions/{id}/reply body."""

    request_id: str
    mode: str | None = Field(
        default=None,
        max_length=64,
        description="Optional mode switch applied when idle before starting this turn.",
    )
    swarm_allowed_agents: list[str] | None = Field(default=None)


class SteerRequest(ReplyBodyFields):
    """POST /sessions/{id}/steer — mid-turn user injection (requires busy session)."""


class QueueRequest(ReplyBodyFields):
    """POST /sessions/{id}/queue — follow-up prompt drained when the session goes idle."""

    request_id: str


class AttachmentUploadResponse(BaseModel):
    """POST /sessions/{id}/attachments response (201)."""

    attachment_id: str
    mime_type: str
    size_bytes: int
    filename: str
    created_at: int


class ReplyResponse(BaseModel):
    """POST /sessions/{id}/reply response (200)."""

    request_id: str


class AdmissionAcceptedResponse(BaseModel):
    """POST /steer, /queue, or /queue/{id}/steer acceptance.

    For ``queue="steer"``, ``request_id`` is the in-flight turn (promote
    included). For ``queue="follow_up"``, it is the follow-up's own id.
    """

    request_id: str
    queue: Literal["steer", "follow_up"]
    position: int


class CancelRequest(BaseModel):
    """POST /sessions/{id}/cancel body."""

    request_id: str


class ToolConfirmationPOST(BaseModel):
    """POST /sessions/{id}/tool-confirmations/{tool_call_id} body."""

    approved: bool
    reason: str | None = None
    always: bool = False
    """When true with approved, remember this tool+resource for the rest of the session."""


class AskUserPOST(BaseModel):
    """POST /sessions/{id}/ask-user/{tool_call_id} body."""

    answer: str


class ElicitationPOST(BaseModel):
    """POST /sessions/{id}/elicitations/{id} body."""

    user_data: Any | None = None


class FrontendToolResultPOST(BaseModel):
    """POST /sessions/{id}/frontend-tool-results/{tool_call_id} body."""

    result: list[dict[str, Any]]
    is_error: bool


class HealthResponse(BaseModel):
    """GET /health response."""

    status: Literal["ok"]
    version: Literal["2.0.0"]
    memory: Literal["enabled", "disabled", "unavailable", "unknown"] = "unknown"
    memory_detail: str | None = None


class SessionUsageResponse(BaseModel):
    """GET /sessions/{id}/usage response."""

    session_id: str
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost_usd: float = 0.0
    period_start: int = 0
    period_end: int = 0
    last_prompt_tokens: int = Field(
        0,
        description="Input (prompt) tokens reported for the most recent completed turn in this session.",
    )
    estimated_prompt_tokens: int = Field(
        0,
        description="Peak pre-stream prompt input token count for the latest turn (provider count_tokens / OpenAI tiktoken); aligns with summarization checks.",
    )
    summarization_threshold_tokens: int = Field(
        0,
        description="``floor(MODEL_CONTEXT_WINDOW * 0.85)`` — same bar as sync summarization in the agent loop.",
    )
    context_window_tokens: int = Field(
        1_000_000,
        description="Configured model context window cap used for UI fill estimates (see MODEL_CONTEXT_WINDOW).",
    )


class UsageBucketResponse(BaseModel):
    """One model or day bucket in GET /usage."""

    key: str
    turns: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


class UsageSeriesPointResponse(BaseModel):
    """One (time bucket, model) cell in GET /usage ``by_bucket_model``."""

    bucket: str
    model: str
    turns: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


class AgentUsageResponse(BaseModel):
    """GET /usage — agent-wide totals plus spend split by model, UTC day, and series."""

    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost_usd: float = 0.0
    period_start: int = 0
    period_end: int = 0
    by_model: list[UsageBucketResponse] = Field(default_factory=list)
    by_day: list[UsageBucketResponse] = Field(default_factory=list)
    by_bucket_model: list[UsageSeriesPointResponse] = Field(default_factory=list)


class HistoryAnchorBody(BaseModel):
    """Stored-row address: the ``anchor`` a chat-history message carries."""

    row_id: str = Field(min_length=1, max_length=128)


class BranchOpRequest(ReplyBodyFields):
    """POST /sessions/{id}/branches — edit, regenerate, rewind, or restore.

    ``message`` / ``content`` are the edited user turn and are required for edit.
    Restore keeps the prefix before the user message and does not start a turn.
    """

    op: Literal["edit", "regenerate", "rewind", "restore"]
    anchor: HistoryAnchorBody
    request_id: str | None = Field(default=None, max_length=128)


class BranchOpResponse(BaseModel):
    """POST /sessions/{id}/branches response. ``request_id`` is the started turn."""

    branch_id: str
    request_id: str | None = None


class HistoryAnchorRequest(BaseModel):
    """POST /sessions/{id}/truncate and /fork — keep through the anchor's turn."""

    anchor: HistoryAnchorBody


class TruncateResponse(BaseModel):
    branch_id: str


class ForkResponse(BaseModel):
    session_id: str


class SetActiveBranchRequest(BaseModel):
    """PUT /sessions/{id}/branches/active body."""

    branch_id: str = Field(min_length=1, max_length=64)


class ModeDefinitionResponse(BaseModel):
    """One configured session mode advertised by GET/PUT /sessions/{id}/mode."""

    name: str
    description: str = ""
    tools: str | list[str] | None = None
    writable_paths: list[str] = Field(default_factory=list)
    allow_task: bool = True


class SessionModeResponse(BaseModel):
    """GET and PUT /sessions/{id}/mode response."""

    mode: str | None = None
    available_modes: list[ModeDefinitionResponse] = Field(default_factory=list)


class SetSessionModeRequest(BaseModel):
    """PUT /sessions/{id}/mode body."""

    mode: str = Field(min_length=1, max_length=64)
    reason: str = Field(default="user", max_length=64)


class CommandDefinitionResponse(BaseModel):
    """One declarative slash command advertised by GET /commands."""

    name: str
    description: str = ""
    mode: str | None = None
    requires_active_plan: bool = False


class CommandsListResponse(BaseModel):
    """GET /commands response."""

    commands: list[CommandDefinitionResponse] = Field(default_factory=list)


class PlanItemResponse(BaseModel):
    """One checklist item parsed from a workspace plan file."""

    text: str
    completed: bool
    line: int


class PlanSummaryResponse(BaseModel):
    """Summary of one workspace plan file."""

    path: str
    title: str
    updated_at: float
    total_items: int
    completed_items: int
    items: list[PlanItemResponse] = Field(default_factory=list)


class SessionPlansResponse(BaseModel):
    """GET and PUT /sessions/{id}/plans response."""

    enabled: bool = True
    plans_dir: str = ".monkeybot/plans"
    active_plan_path: str | None = None
    plans: list[PlanSummaryResponse] = Field(default_factory=list)


class SetActivePlanRequest(BaseModel):
    """PUT /sessions/{id}/plans/active body."""

    path: str | None = Field(default=None, max_length=512)


class InvokeCommandRequest(BaseModel):
    """POST /sessions/{id}/commands/{name} body."""

    args: str = Field(default="", max_length=8000)
    request_id: str | None = Field(default=None, max_length=64)


class ChatTitleRequest(BaseModel):
    """POST /api/chat-title body. Names one persisted chat from its opening turn."""

    session_id: str = Field(min_length=1, max_length=128)

    @field_validator("session_id")
    @classmethod
    def _session_id(cls, value: str) -> str:
        return validate_session_id_component(value.strip())


def error_payload_dict(code: str, message: str, request_id: str) -> dict[str, Any]:
    """Build a JSON-serializable error body for JSONResponse."""
    return {"error": {"code": code, "message": message, "request_id": request_id}}
