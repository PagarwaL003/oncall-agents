"""Language-model backends behind one small interface.

The agents speak a neutral message format (plain dicts, below). Each backend translates it to its
provider's API: Ollama for local runs, Anthropic for cloud runs, and a scripted stand-in for tests.

Messages:
    {"role": "system" | "user", "content": str}
    {"role": "assistant", "content": str, "tool_calls": [ToolCall, ...]}
    {"role": "tool", "tool_call_id": str, "name": str, "content": str}
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

Message = dict[str, Any]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class Reply:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0


class LLM(Protocol):
    name: str

    async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Reply: ...


class LLMError(RuntimeError):
    """The model could not be reached or refused the request."""


# Small local models often write a tool call as JSON in their text instead of using the tool-call
# channel: {"name": "service_health", "parameters": {"service": "orders"}}. Treat that as a call
# when the name is one of the offered tools, so a 3B model can still investigate.
_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)


def calls_in_text(text: str, tools: Sequence[ToolSpec]) -> list[ToolCall]:
    names = {t.name for t in tools}
    match = _JSON_OBJECT.search(text or "")
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []
    items = data if isinstance(data, list) else [data]
    calls = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            return []
        name = item.get("name") or (item.get("function") or {}).get("name")
        args = item.get("parameters", item.get("arguments", item.get("args", {})))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                return []
        if name not in names or not isinstance(args, dict):
            return []
        calls.append(ToolCall(id=f"text-{i}", name=name, args=args))
    return calls


class LoopClients:
    """One async HTTP client per event loop. An httpx-based client belongs to the loop that first
    used it; the eval calls asyncio.run() once per incident, and a client kept from an earlier
    run fails with "Event loop is closed"."""

    def __init__(self, factory: Callable[[], Any]):
        self.factory = factory
        self.loop: Any = None
        self.client: Any = None

    def get(self) -> Any:
        loop = asyncio.get_running_loop()
        if self.client is None or loop is not self.loop:
            self.loop, self.client = loop, self.factory()
        return self.client


class OllamaLLM:
    """A local model served by Ollama (http://localhost:11434)."""

    # 8k tokens keeps a 3B model inside a 4 GB GPU; 16k spilled half of it onto the CPU (3x slower).
    def __init__(
        self, model: str = "qwen2.5:3b", *, num_ctx: int = 8192, temperature: float = 0.0, host: str | None = None, timeout: float = 300.0
    ):
        from ollama import AsyncClient  # imported here so the rest works without the eval extras

        self.model = model
        self.timeout = timeout
        self.name = f"ollama:{model}"
        self.options = {"temperature": temperature, "num_ctx": num_ctx}
        # Ollama silently drops the start of a conversation that outgrows num_ctx, system prompt
        # first. The agent loop shortens old tool answers to stay under this (about 3 characters
        # a token, with room left for the reply and the tool list).
        self.context_chars = int(num_ctx * 3 * 0.75)
        self._clients = LoopClients(lambda: AsyncClient(host=host))

    @staticmethod
    def to_ollama(messages: Sequence[Message]) -> list[dict[str, Any]]:
        out = []
        for m in messages:
            if m["role"] == "assistant":
                item: dict[str, Any] = {"role": "assistant", "content": m.get("content") or ""}
                if m.get("tool_calls"):
                    item["tool_calls"] = [{"function": {"name": c.name, "arguments": c.args}} for c in m["tool_calls"]]
                out.append(item)
            elif m["role"] == "tool":
                out.append({"role": "tool", "tool_name": m["name"], "content": m["content"]})
            else:
                out.append({"role": m["role"], "content": m["content"]})
        return out

    async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Reply:
        from ollama import ResponseError

        started = time.perf_counter()
        request = dict(
            model=self.model,
            messages=self.to_ollama(messages),
            tools=[{"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}} for t in tools]
            or None,
            options=self.options,
            keep_alive="30m",
        )
        # A request can hang with Ollama never seeing it (it stalled one eval for 15 minutes), so
        # each try gets a deadline, and a timed-out try is retried once on a fresh client.
        for attempt in range(2):
            try:
                response = await asyncio.wait_for(self._clients.get().chat(**request), self.timeout)
                break
            except TimeoutError as exc:
                self._clients.client = None
                if attempt == 1:
                    raise LLMError(f"{self.name}: no answer within {self.timeout:.0f}s") from exc
            except (ResponseError, ConnectionError, OSError) as exc:
                raise LLMError(f"{self.name}: {exc}") from exc
        message = response.message
        calls = [
            ToolCall(id=f"call-{i}", name=c.function.name, args=dict(c.function.arguments or {}))
            for i, c in enumerate(message.tool_calls or [])
        ]
        text = message.content or ""
        if not calls and tools:
            calls = calls_in_text(text, tools)
            if calls:
                text = ""
        return Reply(
            text=text,
            tool_calls=calls,
            input_tokens=response.prompt_eval_count or 0,
            output_tokens=response.eval_count or 0,
            seconds=round(time.perf_counter() - started, 2),
        )


class AnthropicLLM:
    """A Claude model through the Anthropic API. Needs ANTHROPIC_API_KEY and the anthropic package."""

    def __init__(self, model: str = "claude-sonnet-5-5", *, max_tokens: int = 4096):
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise LLMError("the anthropic package is not installed (uv sync --group cloud)") from exc
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise LLMError("ANTHROPIC_API_KEY is not set")
        self.model = model
        self.name = f"anthropic:{model}"
        self.max_tokens = max_tokens
        self.context_chars = 400_000
        self._clients = LoopClients(anthropic.AsyncAnthropic)
        self._errors = (anthropic.APIError,)

    @staticmethod
    def to_anthropic(messages: Sequence[Message]) -> tuple[str, list[dict[str, Any]]]:
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        out: list[dict[str, Any]] = []
        for m in messages:
            if m["role"] == "system":
                continue
            if m["role"] == "assistant":
                blocks: list[dict[str, Any]] = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": m["content"]})
                blocks += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.args} for c in m.get("tool_calls") or []]
                out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "(no answer)"}]})
            elif m["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                # Consecutive tool results belong in one user turn.
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) and out[-1]["content"][0].get("type") == "tool_result":
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
            else:
                out.append({"role": "user", "content": m["content"]})
        return system, out

    async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Reply:
        system, converted = self.to_anthropic(messages)
        started = time.perf_counter()
        kwargs: dict[str, Any] = {"model": self.model, "max_tokens": self.max_tokens, "messages": converted}
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.parameters} for t in tools]
        try:
            response = await self._clients.get().messages.create(**kwargs)
        except self._errors as exc:
            raise LLMError(f"{self.name}: {exc}") from exc
        text = "".join(b.text for b in response.content if b.type == "text")
        calls = [ToolCall(id=b.id, name=b.name, args=dict(b.input)) for b in response.content if b.type == "tool_use"]
        return Reply(
            text=text,
            tool_calls=calls,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            seconds=round(time.perf_counter() - started, 2),
        )


class ScriptedLLM:
    """A stand-in model for tests: a function decides each reply from the conversation so far."""

    def __init__(self, script: Callable[[Sequence[Message], Sequence[ToolSpec]], Reply], name: str = "scripted"):
        self.script = script
        self.name = name
        self.context_chars = 400_000
        self.calls: list[tuple[list[Message], list[str]]] = []

    async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Reply:
        self.calls.append((list(messages), [t.name for t in tools]))
        return self.script(messages, tools)


def make_llm(spec: str) -> LLM:
    """Build a backend from "ollama:<model>", "anthropic:<model>" or a bare Ollama model name."""
    provider, _, model = spec.partition(":")
    if provider == "anthropic":
        return AnthropicLLM(model or "claude-sonnet-5-5")
    if provider == "ollama":
        return OllamaLLM(model or "qwen2.5:3b")
    return OllamaLLM(spec)
