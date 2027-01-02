from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from monkeybot.core.path_safety import validate_session_id_component


class ErrorBody(BaseModel):
    code: str
    message: str
    request_id: str


class ErrorEnvelope(BaseModel):
    error: ErrorBody


class RevertChangesRequest(BaseModel):
    change_ids: list[str] | None = None
    request_id: str | None = None
    force: bool = False


class APIError(Exception):
    def __init__(self, status_code: int, code: str, message: str, request_id: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.request_id = request_id


class CreateSessionRequest(BaseModel):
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
    session_id: str
    created_at: int = Field(..., description="Unix time in milliseconds.")


class WarmPrefixRequest(BaseModel):
    session_id: str | None = Field(default=None, max_length=128)


class WarmPrefixResponse(BaseModel):
    scheduled: bool


class DeleteSessionResponse(BaseModel):
    deleted: bool
    transcript_dir: str | None = Field(
        default=None,
        description="Absolute path to the session transcript folder when capture was enabled.",
    )


class ReplyBodyFields(BaseModel):
    message: str | None = Field(default=None, max_length=32000)
    content: list[dict[str, Any]] | None = None


class ReplyRequest(ReplyBodyFields):
    request_id: str
    mode: str | None = Field(
        default=None,
        max_length=64,
        description="Optional mode switch applied when idle before starting this turn.",
    )
    swarm_allowed_agents: list[str] | None = Field(default=None)


class SteerRequest(ReplyBodyFields): ...


class QueueRequest(ReplyBodyFields):
    request_id: str


class AttachmentUploadResponse(BaseModel):
    attachment_id: str
    mime_type: str
    size_bytes: int
    filename: str
    created_at: int


class ReplyResponse(BaseModel):
    request_id: str


class AdmissionAcceptedResponse(BaseModel):
    request_id: str
    queue: Literal["steer", "follow_up"]
    position: int


class CancelRequest(BaseModel):
    request_id: str


class ToolConfirmationPOST(BaseModel):
    approved: bool
    reason: str | None = None
    always: bool = False
    """When true with approved, remember this tool+resource for the rest of the session."""


class AskUserPOST(BaseModel):
    answer: str


class ElicitationPOST(BaseModel):
    user_data: Any | None = None


class FrontendToolResultPOST(BaseModel):
    result: list[dict[str, Any]]
    is_error: bool


class HealthResponse(BaseModel):
    status: Literal["ok"]
    version: Literal["2.0.0"]
    memory: Literal["enabled", "disabled", "unavailable", "unknown"] = "unknown"
    memory_detail: str | None = None
    config_warnings: list[str] = Field(default_factory=list)


class SessionUsageResponse(BaseModel):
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
    key: str
    turns: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


class UsageSeriesPointResponse(BaseModel):
    bucket: str
    model: str
    turns: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


class AgentUsageResponse(BaseModel):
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
    row_id: str = Field(min_length=1, max_length=128)


class BranchOpRequest(ReplyBodyFields):
    op: Literal["edit", "regenerate", "rewind", "restore"]
    anchor: HistoryAnchorBody
    request_id: str | None = Field(default=None, max_length=128)


class BranchOpResponse(BaseModel):
    branch_id: str
    request_id: str | None = None
    messages: list[dict[str, Any]] | None = None
    branch_points: list[dict[str, Any]] | None = None


class HistoryAnchorRequest(BaseModel):
    anchor: HistoryAnchorBody


class TruncateResponse(BaseModel):
    branch_id: str


class ForkResponse(BaseModel):
    session_id: str


class SetActiveBranchRequest(BaseModel):
    branch_id: str = Field(min_length=1, max_length=64)


class ModeDefinitionResponse(BaseModel):
    name: str
    description: str = ""
    tools: str | list[str] | None = None
    writable_paths: list[str] = Field(default_factory=list)
    allow_task: bool = True


class SessionModeResponse(BaseModel):
    mode: str | None = None
    available_modes: list[ModeDefinitionResponse] = Field(default_factory=list)


class SetSessionModeRequest(BaseModel):
    mode: str = Field(min_length=1, max_length=64)
    reason: str = Field(default="user", max_length=64)


class CommandDefinitionResponse(BaseModel):
    name: str
    description: str = ""
    mode: str | None = None
    requires_active_plan: bool = False


class CommandsListResponse(BaseModel):
    commands: list[CommandDefinitionResponse] = Field(default_factory=list)


class PlanItemResponse(BaseModel):
    text: str
    completed: bool
    line: int


class PlanSummaryResponse(BaseModel):
    path: str
    title: str
    updated_at: float
    total_items: int
    completed_items: int
    items: list[PlanItemResponse] = Field(default_factory=list)


class SessionPlansResponse(BaseModel):
    enabled: bool = True
    plans_dir: str = ".monkeybot/plans"
    active_plan_path: str | None = None
    plans: list[PlanSummaryResponse] = Field(default_factory=list)


class SetActivePlanRequest(BaseModel):
    path: str | None = Field(default=None, max_length=512)


class InvokeCommandRequest(BaseModel):
    args: str = Field(default="", max_length=8000)
    request_id: str | None = Field(default=None, max_length=64)


class ChatTitleRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)

    @field_validator("session_id")
    @classmethod
    def _session_id(cls, value: str) -> str:
        return validate_session_id_component(value.strip())


def error_payload_dict(code: str, message: str, request_id: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "request_id": request_id}}
