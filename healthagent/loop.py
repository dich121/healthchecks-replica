"""OpenAI-compatible function-calling loop and deterministic test model."""
from __future__ import annotations

import copy
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence

from .tools import ToolRegistry


SYSTEM_PROMPT = """你是 Healthchecks 运维 Agent，只能通过提供的工具读取或修改当前项目的数据。

规则：
1. 关于检查项状态、数量、时间的信息，必须先调用工具，不要编造 id、状态或时间。
2. 用户查询状态或排查故障时先调用 list_checks；需要详情再调用 get_check。
3. 只有用户明确要求时才调用 create_check / ping_check / pause_check / resume_check。
4. 工具返回 ok=false 时，根据 error.code / error.message 修正参数；无法修正时向用户说明。
5. 最后用中文简洁回答，列出你依据的关键数据。
"""


class ModelError(Exception):
    """The language model request or response failed."""


class ChatModel(Protocol):
    def complete(self, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]]) -> dict[str, Any]: ...


@dataclass
class AgentResult:
    answer: str
    steps: int
    finished: bool
    messages: list[dict[str, Any]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)


class ScriptedModel:
    """Deterministic model double: returns canned assistant messages and records calls."""

    def __init__(self, responses: Sequence[dict[str, Any]]):
        self._responses = [copy.deepcopy(response) for response in responses]
        self.calls: list[dict[str, Any]] = []

    def complete(self, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(copy.deepcopy({"messages": messages, "tools": tools}))
        if not self._responses:
            raise ModelError("scripted model has no more responses")
        return copy.deepcopy(self._responses.pop(0))


class AgentLoop:
    """A small ReAct-style loop using the provider's native function calling."""

    def __init__(self, model: ChatModel, registry: ToolRegistry, *, max_steps: int = 8,
                 system_prompt: str = SYSTEM_PROMPT):
        if max_steps < 1:
            raise ValueError("max_steps must be >= 1")
        self.model = model
        self.registry = registry
        self.max_steps = max_steps
        self.system_prompt = system_prompt

    def run(self, user_message: str) -> AgentResult:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": user_message},
        ]
        trace: list[dict[str, Any]] = []

        for step in range(1, self.max_steps + 1):
            assistant = self.model.complete(messages, self.registry.openai_tools())
            if not isinstance(assistant, dict):
                raise ModelError("assistant message must be a JSON object")
            tool_calls = assistant.get("tool_calls") or []
            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": assistant.get("content"),
            }
            if tool_calls:
                assistant_message["tool_calls"] = tool_calls
            messages.append(assistant_message)
            trace.append({
                "step": step, "type": "assistant",
                "content": assistant.get("content"),
                "tool_calls": [
                    {
                        "name": (call.get("function") or {}).get("name"),
                        "arguments": (call.get("function") or {}).get("arguments"),
                    }
                    for call in tool_calls
                ],
            })

            if not tool_calls:
                return AgentResult((assistant.get("content") or "").strip(), step, True,
                                   messages, trace)

            for index, call in enumerate(tool_calls):
                function = call.get("function") or {}
                name = function.get("name") or ""
                raw_arguments = function.get("arguments", "{}")
                if isinstance(raw_arguments, dict):
                    arguments: Any = raw_arguments
                else:
                    try:
                        arguments = json.loads(raw_arguments or "{}")
                    except (TypeError, json.JSONDecodeError) as exc:
                        arguments = None
                        outcome = {"ok": False, "error": {
                            "code": "invalid_arguments_json",
                            "message": f"argument string is not JSON: {exc}",
                        }}
                    else:
                        outcome = None
                if arguments is not None:
                    if not isinstance(arguments, dict):
                        outcome = {"ok": False, "error": {
                            "code": "invalid_arguments",
                            "message": "arguments must decode to a JSON object",
                        }}
                    else:
                        outcome = self.registry.call(name, arguments)
                else:
                    outcome = outcome or {"ok": False, "error": {
                        "code": "invalid_arguments", "message": "invalid arguments"}}

                call_id = call.get("id") or f"call_{step}_{index}"
                messages.append({
                    "role": "tool", "tool_call_id": call_id,
                    "content": json.dumps(outcome, ensure_ascii=False),
                })
                trace.append({
                    "step": step, "type": "tool", "name": name,
                    "arguments": arguments if isinstance(arguments, dict) else raw_arguments,
                    "ok": bool(outcome.get("ok")),
                })

        return AgentResult(
            f"已达到最大工具调用步数（{self.max_steps}），任务未完成。",
            self.max_steps, False, messages, trace,
        )


class OpenAICompatibleModel:
    """Minimal /chat/completions client using only urllib from the stdlib."""

    def __init__(self, api_key: str, model: str, *,
                 base_url: str = "https://api.openai.com/v1", timeout: float = 60.0):
        if not api_key:
            raise ValueError("api_key must not be empty")
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> "OpenAICompatibleModel":
        api_key = os.environ.get("OPENAI_API_KEY", "")
        if not api_key:
            raise ModelError("OPENAI_API_KEY is not set")
        return cls(
            api_key,
            os.environ.get("OPENAI_MODEL", "gpt-4.1-mini"),
            base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        )

    def complete(self, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
        }
        if tools:
            payload["tools"] = tools
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.api_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise ModelError(f"chat completions HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ModelError(f"chat completions request failed: {exc}") from exc
        try:
            data = json.loads(body)
            message = data["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ModelError("unexpected chat completions response") from exc
        try:
            result: dict[str, Any] = {"role": "assistant", "content": message.get("content")}
            tool_calls = message.get("tool_calls")
            if tool_calls:
                result["tool_calls"] = tool_calls
            return result
        except (AttributeError, TypeError) as exc:
            raise ModelError("unexpected assistant message in chat completions response") from exc
