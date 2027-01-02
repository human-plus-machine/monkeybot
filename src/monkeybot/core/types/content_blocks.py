from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import ClassVar, Literal, Self, TypeAlias, cast

_DISPATCH: dict[str, type[ContentBlock]] = {}


def _drop_none(values: dict[str, object | None]) -> dict[str, object]:
    return {k: v for k, v in values.items() if v is not None}


def _require_str(d: Mapping[str, object], key: str, *, context: str) -> str:
    if key not in d:
        raise ValueError(f"{context}: missing required field {key!r}")
    val = d[key]
    if not isinstance(val, str):
        raise ValueError(f"{context}: field {key!r} must be a string, got {type(val).__name__}")
    return val


def _optional_str(d: Mapping[str, object], key: str) -> str | None:
    if key not in d or d[key] is None:
        return None
    val = d[key]
    if not isinstance(val, str):
        raise ValueError(
            f"optional field {key!r}: expected string or null, got {type(val).__name__}"
        )
    return val


def _require_dict(d: Mapping[str, object], key: str, context: str) -> dict[str, object]:
    if key not in d:
        raise ValueError(f"{context}: missing required field {key!r}")
    val = d[key]
    if not isinstance(val, dict):
        raise ValueError(
            f"{context}: field {key!r} must be a JSON object, got {type(val).__name__}"
        )
    return val


def _optional_dict(d: Mapping[str, object], key: str, *, context: str) -> dict[str, object] | None:
    if key not in d or d[key] is None:
        return None
    val = d[key]
    if not isinstance(val, dict):
        raise ValueError(
            f"{context}: field {key!r} must be a JSON object or null, got {type(val).__name__}"
        )
    return val


def _require_bool(d: Mapping[str, object], key: str, *, context: str) -> bool:
    if key not in d:
        raise ValueError(f"{context}: missing required field {key!r}")
    val = d[key]
    if not isinstance(val, bool):
        raise ValueError(f"{context}: field {key!r} must be a boolean, got {type(val).__name__}")
    return val


def _parse_tool_response_is_error(d: Mapping[str, object], *, context: str) -> bool:
    if "isError" not in d or d["isError"] is None:
        return False
    return _require_bool(d, "isError", context=context)


def _require_block_list(d: Mapping[str, object], key: str, *, context: str) -> list[ContentBlock]:
    if key not in d:
        raise ValueError(f"{context}: missing required field {key!r}")
    val = d[key]
    if not isinstance(val, list):
        raise ValueError(f"{context}: field {key!r} must be a list, got {type(val).__name__}")
    blocks: list[ContentBlock] = []
    for i, item in enumerate(val):
        if not isinstance(item, dict):
            raise ValueError(
                f"{context}: {key!r}[{i}] must be a JSON object, got {type(item).__name__}"
            )
        blocks.append(ContentBlock.from_dict(item))
    return blocks


def _require_args_dict(d: Mapping[str, object], key: str, *, context: str) -> dict[str, object]:
    return _require_dict(d, key, context)


def _action_data_from_mapping(data: Mapping[str, object]) -> ActionRequiredData:
    action_type = _require_str(data, "actionType", context="ActionRequired.data")
    ctx = "ActionRequired.data"
    if action_type == ToolConfirmationAction.ACTION_TYPE:
        return ToolConfirmationAction(
            id=_require_str(data, "id", context=f"{ctx}.toolConfirmation"),
            tool_name=_require_str(data, "toolName", context=f"{ctx}.toolConfirmation"),
            arguments=_require_args_dict(data, "arguments", context=f"{ctx}.toolConfirmation"),
            prompt=_optional_str(data, "prompt"),
        )
    if action_type == ElicitationAction.ACTION_TYPE:
        return ElicitationAction(
            id=_require_str(data, "id", context=f"{ctx}.elicitation"),
            message=_require_str(data, "message", context=f"{ctx}.elicitation"),
            requested_schema=_require_dict(data, "requestedSchema", context=f"{ctx}.elicitation"),
        )
    if action_type == ElicitationResponseAction.ACTION_TYPE:
        return ElicitationResponseAction(
            id=_require_str(data, "id", context=f"{ctx}.elicitationResponse"),
            user_data=_require_dict(data, "userData", context=f"{ctx}.elicitationResponse"),
        )
    raise ValueError(f"{ctx}: unknown actionType: {action_type!r}")


def _action_data_to_dict(data: ActionRequiredData) -> dict[str, object]:
    if isinstance(data, ToolConfirmationAction):
        inner: dict[str, object | None] = {
            "actionType": data.ACTION_TYPE,
            "id": data.id,
            "toolName": data.tool_name,
            "arguments": data.arguments,
            "prompt": data.prompt,
        }
        return _drop_none(inner)
    if isinstance(data, ElicitationAction):
        return {
            "actionType": data.ACTION_TYPE,
            "id": data.id,
            "message": data.message,
            "requestedSchema": data.requested_schema,
        }
    if isinstance(data, ElicitationResponseAction):
        return {
            "actionType": data.ACTION_TYPE,
            "id": data.id,
            "userData": data.user_data,
        }
    raise TypeError(f"unsupported ActionRequiredData: {type(data)!r}")


def _notification_type_from_wire(
    d: Mapping[str, object], *, context: str
) -> SystemNotificationType:
    raw = _require_str(d, "notificationType", context=context)
    if raw not in SYSTEM_NOTIFICATION_TYPES:
        raise ValueError(f"{context}: invalid notificationType: {raw!r}")
    return raw  # type: ignore[return-value]


class ContentBlock(ABC):
    __slots__ = ()
    TYPE: ClassVar[str]

    @abstractmethod
    def to_dict(self) -> dict[str, object]: ...

    @classmethod
    @abstractmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self: ...

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> Self:
        if cls is ContentBlock:
            tag = d.get("type")
            if not isinstance(tag, str) or tag not in _DISPATCH:
                raise ValueError(f"unknown ContentBlock type: {tag!r}")
            concrete = _DISPATCH[tag]
            return cast(Self, concrete._from_dict_payload(d))
        tag = d.get("type")
        if not isinstance(tag, str) or tag != cls.TYPE:
            raise ValueError(f"expected ContentBlock type {cls.TYPE!r}, got {tag!r}")
        return cls._from_dict_payload(d)


@dataclass(frozen=True, kw_only=True, slots=True)
class ToolConfirmationAction:
    ACTION_TYPE: ClassVar[str] = "toolConfirmation"
    id: str
    tool_name: str
    arguments: dict[str, object]
    prompt: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class ElicitationAction:
    ACTION_TYPE: ClassVar[str] = "elicitation"
    id: str
    message: str
    requested_schema: dict[str, object]


@dataclass(frozen=True, kw_only=True, slots=True)
class ElicitationResponseAction:
    ACTION_TYPE: ClassVar[str] = "elicitationResponse"
    id: str
    user_data: dict[str, object]


ActionRequiredData: TypeAlias = (
    ToolConfirmationAction | ElicitationAction | ElicitationResponseAction
)

SYSTEM_NOTIFICATION_TYPES: tuple[str, ...] = (
    "thinkingMessage",
    "inlineMessage",
    "creditsExhausted",
    "verifierVerdict",
)
SystemNotificationType = Literal[
    "thinkingMessage", "inlineMessage", "creditsExhausted", "verifierVerdict"
]


@dataclass(frozen=True, kw_only=True, slots=True)
class Text(ContentBlock):
    TYPE: ClassVar[str] = "text"
    text: str

    def to_dict(self) -> dict[str, object]:
        return {"type": self.TYPE, "text": self.text}

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(text=_require_str(payload, "text", context="Text"))


IMAGE_TOKEN_ESTIMATE = 2000


@dataclass(frozen=True, kw_only=True, slots=True)
class Image(ContentBlock):
    TYPE: ClassVar[str] = "image"
    mime_type: str
    data: str
    metadata: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        return _drop_none(
            {
                "type": self.TYPE,
                "mimeType": self.mime_type,
                "data": self.data,
                "metadata": self.metadata,
            }
        )

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(
            mime_type=_require_str(payload, "mimeType", context="Image"),
            data=_require_str(payload, "data", context="Image"),
            metadata=_optional_dict(payload, "metadata", context="Image"),
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class File(ContentBlock):
    TYPE: ClassVar[str] = "file"
    mime_type: str
    data: str
    metadata: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        return _drop_none(
            {
                "type": self.TYPE,
                "mimeType": self.mime_type,
                "data": self.data,
                "metadata": self.metadata,
            }
        )

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(
            mime_type=_require_str(payload, "mimeType", context="File"),
            data=_require_str(payload, "data", context="File"),
            metadata=_optional_dict(payload, "metadata", context="File"),
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class AttachmentRef(ContentBlock):
    TYPE: ClassVar[str] = "attachmentRef"
    attachment_id: str
    mime_type: str
    metadata: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        return _drop_none(
            {
                "type": self.TYPE,
                "attachmentId": self.attachment_id,
                "mimeType": self.mime_type,
                "metadata": self.metadata,
            }
        )

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(
            attachment_id=_require_str(payload, "attachmentId", context="AttachmentRef"),
            mime_type=_require_str(payload, "mimeType", context="AttachmentRef"),
            metadata=_optional_dict(payload, "metadata", context="AttachmentRef"),
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class AttachmentDescriptor(ContentBlock):
    TYPE: ClassVar[str] = "attachmentDescriptor"
    attachment_id: str
    mime_type: str
    description: str
    metadata: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        return _drop_none(
            {
                "type": self.TYPE,
                "attachmentId": self.attachment_id,
                "mimeType": self.mime_type,
                "description": self.description,
                "metadata": self.metadata,
            }
        )

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(
            attachment_id=_require_str(payload, "attachmentId", context="AttachmentDescriptor"),
            mime_type=_require_str(payload, "mimeType", context="AttachmentDescriptor"),
            description=_require_str(payload, "description", context="AttachmentDescriptor"),
            metadata=_optional_dict(payload, "metadata", context="AttachmentDescriptor"),
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class FrozenAttachmentMetadata(ContentBlock):
    TYPE: ClassVar[str] = "frozenAttachmentMetadata"
    kind: str
    mime_type: str | None = None
    attachment_id: str | None = None
    path: str | None = None
    filename: str | None = None

    def to_dict(self) -> dict[str, object]:
        return _drop_none(
            {
                "type": self.TYPE,
                "kind": self.kind,
                "mimeType": self.mime_type,
                "attachmentId": self.attachment_id,
                "path": self.path,
                "filename": self.filename,
            }
        )

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(
            kind=_require_str(payload, "kind", context="FrozenAttachmentMetadata"),
            mime_type=_optional_str(payload, "mimeType"),
            attachment_id=_optional_str(payload, "attachmentId"),
            path=_optional_str(payload, "path"),
            filename=_optional_str(payload, "filename"),
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class ToolRequest(ContentBlock):
    TYPE: ClassVar[str] = "toolRequest"
    id: str
    name: str
    args: dict[str, object]
    parse_error: str | None = None
    metadata: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        meta = self.metadata if self.metadata else None
        return _drop_none(
            {
                "type": self.TYPE,
                "id": self.id,
                "name": self.name,
                "args": self.args,
                "parseError": self.parse_error,
                "metadata": meta,
            }
        )

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(
            id=_require_str(payload, "id", context="ToolRequest"),
            name=_require_str(payload, "name", context="ToolRequest"),
            args=_require_args_dict(payload, "args", context="ToolRequest"),
            parse_error=_optional_str(payload, "parseError"),
            metadata=_optional_dict(payload, "metadata", context="ToolRequest"),
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class ToolResponse(ContentBlock):
    TYPE: ClassVar[str] = "toolResponse"
    id: str
    tool_name: str
    result: list[ContentBlock]
    is_error: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "type": self.TYPE,
            "id": self.id,
            "toolName": self.tool_name,
            "result": [b.to_dict() for b in self.result],
            "isError": self.is_error,
        }

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(
            id=_require_str(payload, "id", context="ToolResponse"),
            tool_name=_require_str(payload, "toolName", context="ToolResponse"),
            result=_require_block_list(payload, "result", context="ToolResponse"),
            is_error=_parse_tool_response_is_error(payload, context="ToolResponse"),
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class ToolConfirmationRequest(ContentBlock):
    TYPE: ClassVar[str] = "toolConfirmationRequest"
    id: str
    tool_name: str
    arguments: dict[str, object]
    prompt: str | None = None

    def to_dict(self) -> dict[str, object]:
        return _drop_none(
            {
                "type": self.TYPE,
                "id": self.id,
                "toolName": self.tool_name,
                "arguments": self.arguments,
                "prompt": self.prompt,
            }
        )

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(
            id=_require_str(payload, "id", context="ToolConfirmationRequest"),
            tool_name=_require_str(payload, "toolName", context="ToolConfirmationRequest"),
            arguments=_require_args_dict(payload, "arguments", context="ToolConfirmationRequest"),
            prompt=_optional_str(payload, "prompt"),
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class FrontendToolRequest(ContentBlock):
    TYPE: ClassVar[str] = "frontendToolRequest"
    id: str
    name: str
    args: dict[str, object]
    parse_error: str | None = None

    def to_dict(self) -> dict[str, object]:
        return _drop_none(
            {
                "type": self.TYPE,
                "id": self.id,
                "name": self.name,
                "args": self.args,
                "parseError": self.parse_error,
            }
        )

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(
            id=_require_str(payload, "id", context="FrontendToolRequest"),
            name=_require_str(payload, "name", context="FrontendToolRequest"),
            args=_require_args_dict(payload, "args", context="FrontendToolRequest"),
            parse_error=_optional_str(payload, "parseError"),
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class Thinking(ContentBlock):
    TYPE: ClassVar[str] = "thinking"
    thinking: str
    signature: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"type": self.TYPE, "thinking": self.thinking, "signature": self.signature}

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        thinking = _require_str(payload, "thinking", context="Thinking")
        sig_raw = payload.get("signature")
        if sig_raw is None:
            signature = ""
        elif not isinstance(sig_raw, str):
            raise ValueError(
                f"Thinking: field 'signature' must be a string, got {type(sig_raw).__name__}"
            )
        else:
            signature = sig_raw
        return cls(thinking=thinking, signature=signature)


@dataclass(frozen=True, kw_only=True, slots=True)
class RedactedThinking(ContentBlock):
    TYPE: ClassVar[str] = "redactedThinking"
    data: str

    def to_dict(self) -> dict[str, object]:
        return {"type": self.TYPE, "data": self.data}

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(data=_require_str(payload, "data", context="RedactedThinking"))


@dataclass(frozen=True, kw_only=True, slots=True)
class SystemNotification(ContentBlock):
    TYPE: ClassVar[str] = "systemNotification"
    notification_type: SystemNotificationType
    msg: str
    data: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        return _drop_none(
            {
                "type": self.TYPE,
                "notificationType": self.notification_type,
                "msg": self.msg,
                "data": self.data,
            }
        )

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        return cls(
            notification_type=_notification_type_from_wire(payload, context="SystemNotification"),
            msg=_require_str(payload, "msg", context="SystemNotification"),
            data=_optional_dict(payload, "data", context="SystemNotification"),
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class ActionRequired(ContentBlock):
    TYPE: ClassVar[str] = "actionRequired"
    data: ActionRequiredData

    def to_dict(self) -> dict[str, object]:
        return {"type": self.TYPE, "data": _action_data_to_dict(self.data)}

    @classmethod
    def _from_dict_payload(cls, payload: Mapping[str, object]) -> Self:
        inner = _require_dict(payload, "data", "ActionRequired")
        return cls(data=_action_data_from_mapping(inner))


_DISPATCH.update(
    {
        "text": Text,
        "image": Image,
        "file": File,
        "attachmentRef": AttachmentRef,
        "attachmentDescriptor": AttachmentDescriptor,
        "frozenAttachmentMetadata": FrozenAttachmentMetadata,
        "toolRequest": ToolRequest,
        "toolResponse": ToolResponse,
        "toolConfirmationRequest": ToolConfirmationRequest,
        "actionRequired": ActionRequired,
        "frontendToolRequest": FrontendToolRequest,
        "thinking": Thinking,
        "redactedThinking": RedactedThinking,
        "systemNotification": SystemNotification,
    }
)


__all__ = [
    "ActionRequired",
    "ActionRequiredData",
    "AttachmentDescriptor",
    "AttachmentRef",
    "ContentBlock",
    "ElicitationAction",
    "ElicitationResponseAction",
    "File",
    "FrontendToolRequest",
    "FrozenAttachmentMetadata",
    "IMAGE_TOKEN_ESTIMATE",
    "Image",
    "RedactedThinking",
    "SystemNotification",
    "SystemNotificationType",
    "Text",
    "Thinking",
    "ToolConfirmationAction",
    "ToolConfirmationRequest",
    "ToolRequest",
    "ToolResponse",
]
