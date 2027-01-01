from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class Message:
    role: str
    content: str
    timestamp: str
    trace_id: str


@dataclass
class ExecutionResult:
    stdout: str
    stderr: str
    exit_code: int


class MonkeybotError(Exception):
    pass


class AgentError(MonkeybotError):
    pass


class LLMError(MonkeybotError):
    pass


class SecurityError(MonkeybotError):
    pass


class AgentCoreInterface(ABC):
    @abstractmethod
    async def process_message(self, user_id: str, content: str, trace_id: str) -> str:
        pass
