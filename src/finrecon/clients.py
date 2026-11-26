"""模型客户端：本地 Ollama（原生 function calling）+ 离线假客户端。

统一接口 ``chat(messages, tools=..., ...) -> Reply``，让 agent 只依赖这一层，
换模型/换推理后端不需要改 agent 代码。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]
    call_id: str = ""


@dataclass
class Reply:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    done_reason: str = ""
    context_overflow: bool = False

    @property
    def wants_tool(self) -> bool:
        return bool(self.tool_calls)


class ChatClient(Protocol):
    model: str

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        timeout: int = 1800,
    ) -> Reply: ...


def _tool_call_from_raw(raw: Any, index: int) -> ToolCall | None:
    if not isinstance(raw, dict):
        return None
    function = raw.get("function") or {}
    name = function.get("name") or raw.get("name")
    if not name:
        return None
    arguments = function.get("arguments", raw.get("arguments", {}))
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            arguments = {}
    if not isinstance(arguments, dict):
        arguments = {}
    return ToolCall(name=str(name), arguments=arguments, call_id=str(raw.get("id", index)))


class OllamaChatClient:
    """本地 Ollama 客户端，原生 tools。"""

    def __init__(
        self,
        model: str = "qwen2.5:7b",
        host: str = "http://127.0.0.1:11434",
        num_ctx: int = 20480,
    ) -> None:
        self.model = model
        self.host = host.rstrip("/")
        self.num_ctx = num_ctx
        self.last_usage: dict[str, int] = {}

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        timeout: int = 1800,
    ) -> Reply:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": {
                "temperature": temperature,
                "num_ctx": self.num_ctx,
                "num_predict": max_tokens,
            },
        }
        if tools:
            payload["tools"] = tools

        request = urllib.request.Request(
            f"{self.host}/api/chat",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8", errors="replace"))

        message = body.get("message") or {}
        prompt_tokens = int(body.get("prompt_eval_count") or 0)
        completion_tokens = int(body.get("eval_count") or 0)
        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
        self.last_usage = usage
        raw_calls = message.get("tool_calls") or []
        calls = [
            call
            for index, raw in enumerate(raw_calls)
            if (call := _tool_call_from_raw(raw, index)) is not None
        ]
        return Reply(
            text=str(message.get("content") or ""),
            tool_calls=calls,
            usage=usage,
            done_reason=str(body.get("done_reason") or ""),
            context_overflow=prompt_tokens >= self.num_ctx,
        )


class OpenAIChatClient:
    """OpenAI-compatible local inference, including vLLM tool calls."""

    def __init__(self, model: str, host: str = "http://127.0.0.1:8014/v1") -> None:
        self.model = model
        self.host = host.rstrip("/")

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        timeout: int = 1800,
    ) -> Reply:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        request = urllib.request.Request(
            f"{self.host}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Model API HTTP {exc.code}: {detail}") from exc
        choice = body["choices"][0]
        message = choice["message"]
        usage = body.get("usage") or {}
        return Reply(
            text=message.get("content") or "",
            tool_calls=[
                call
                for index, raw in enumerate(message.get("tool_calls") or [])
                if (call := _tool_call_from_raw(raw, index)) is not None
            ],
            usage={key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens") if key in usage},
            done_reason=choice.get("finish_reason") or "",
        )


class ScriptedClient:
    """按脚本回放，用于离线测试 agent 循环（不联网、结果确定）。"""

    def __init__(self, replies: list[Reply | str], model: str = "scripted") -> None:
        self.model = model
        self._replies = [Reply(text=r) if isinstance(r, str) else r for r in replies]
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        timeout: int = 1800,
    ) -> Reply:
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        if not self._replies:
            return Reply(text="")
        reply = self._replies.pop(0)
        reply.usage = dict(reply.usage or {"prompt_tokens": 100, "completion_tokens": 50})
        return reply
