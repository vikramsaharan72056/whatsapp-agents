"""Chat completions with tool calling against any OpenAI-compatible endpoint.

Ollama, vLLM, OpenAI and most hosted gateways speak this protocol, so the
provider is changed with configuration only (``LLM_BASE_URL``, ``LLM_MODEL``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from app.common.errors import PermanentError, TransientError, classify_http_status

logger = logging.getLogger(__name__)

SERVICE = "llm"


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class AssistantTurn:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)

    def as_message(self) -> dict[str, Any]:
        """The turn in the shape the API expects back in the history."""
        message: dict[str, Any] = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
                }
                for call in self.tool_calls
            ]
        return message


class ChatModel(Protocol):
    def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AssistantTurn: ...


class OpenAICompatibleChatModel:
    def __init__(self, *, base_url: str, model: str, api_key: str, timeout_seconds: float) -> None:
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._model = model
        self._http = httpx.Client(
            timeout=timeout_seconds, headers={"Authorization": f"Bearer {api_key}"}
        )

    @retry(
        retry=retry_if_exception_type(TransientError),
        stop=stop_after_attempt(3),
        wait=wait_exponential_jitter(multiplier=1, max=10),
        reraise=True,
    )
    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AssistantTurn:
        body = {
            "model": self._model,
            "messages": messages,
            "tools": tools,
            "temperature": 0,
        }
        try:
            response = self._http.post(self._url, json=body)
        except httpx.TransportError as exc:
            raise TransientError(SERVICE, f"network error: {type(exc).__name__}") from exc
        if not response.is_success:
            raise classify_http_status(
                SERVICE, response.status_code, f"HTTP {response.status_code}"
            )
        try:
            message = response.json()["choices"][0]["message"]
        except (ValueError, KeyError, IndexError) as exc:
            raise PermanentError(SERVICE, "unexpected response shape") from exc
        return AssistantTurn(
            content=message.get("content"),
            tool_calls=[_parse_tool_call(raw) for raw in message.get("tool_calls") or []],
        )


def _parse_tool_call(raw: dict[str, Any]) -> ToolCall:
    function = raw.get("function", {})
    arguments = function.get("arguments") or {}
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError:
            # Passed through as-is; the tool's validation reports it back to
            # the model, which can then correct itself.
            arguments = {"_unparseable": arguments}
    return ToolCall(
        id=str(raw.get("id", "")),
        name=str(function.get("name", "")),
        arguments=arguments if isinstance(arguments, dict) else {},
    )
