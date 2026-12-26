"""The agent loop: the model thinks, calls tools, reads the answers, and repeats until it answers.

Every agent ends with a JSON object (its findings, a plan, a diagnosis). The loop guards against
the ways models, small local ones above all, go wrong:

- the same call made again: the cached answer comes back with a note, and it costs a step;
- no JSON in the final answer: one reminder, without tools, asking for just the JSON;
- the step limit: the model is told to stop and answer with what it has.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .llm import LLM, LLMError, Message, Reply
from .toolbox import AgentTools
from .tracing import Tracer


@dataclass
class AgentRun:
    agent: str
    answer: str = ""
    data: dict[str, Any] | None = None
    steps: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    stopped: str = "answered"  # answered | step_limit | no_json | llm_error
    error: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def extract_json(text: str) -> dict[str, Any] | None:
    """The first JSON object in the text (fenced or bare), or None."""
    decoder = json.JSONDecoder()
    for start, ch in enumerate(text or ""):
        if ch != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


SHORT = 400  # characters kept of a tool answer that had to be shortened


def fit(messages: list[Message], budget: int) -> int:
    """Shorten the oldest tool answers until the conversation fits in `budget` characters.
    The system prompt, the task and the latest answer are never touched. Returns how many
    answers were shortened."""
    def size() -> int:
        return sum(len(m.get("content") or "") for m in messages)

    shortened = 0
    tool_indexes = [i for i, m in enumerate(messages) if m["role"] == "tool"][:-1]
    for i in tool_indexes:
        if size() <= budget:
            break
        content = messages[i]["content"]
        if len(content) > SHORT + 50:
            messages[i] = {**messages[i], "content": content[:SHORT] + "\n[... shortened to save room; call again if you need it]"}
            shortened += 1
    return shortened


def _missing(data: dict[str, Any] | None, required: tuple[str, ...]) -> list[str]:
    if data is None:
        return list(required) or ["a JSON object"]
    return [key for key in required if key not in data]


async def run_agent(
    name: str,
    system: str,
    task: str,
    llm: LLM,
    tools: AgentTools | None,
    tracer: Tracer,
    *,
    max_steps: int = 8,
    required: tuple[str, ...] = (),
) -> AgentRun:
    run = AgentRun(agent=name)
    messages: list[Message] = [{"role": "system", "content": system}, {"role": "user", "content": task}]
    specs = tools.specs if tools else []
    seen: dict[str, str] = {}

    budget = getattr(llm, "context_chars", 400_000)

    async def ask(offer_tools: bool) -> Reply:
        shortened = fit(messages, budget)
        with tracer.span("llm", agent=name, model=llm.name, messages=len(messages), shortened=shortened or None) as span:
            reply = await llm.chat(messages, specs if offer_tools else [])
            span.set(input_tokens=reply.input_tokens, output_tokens=reply.output_tokens, tool_calls=len(reply.tool_calls))
        run.input_tokens += reply.input_tokens
        run.output_tokens += reply.output_tokens
        run.seconds += reply.seconds
        return reply

    with tracer.span(f"agent {name}", agent=name, model=llm.name) as agent_span:
        try:
            reply = await ask(offer_tools=bool(specs))
            while reply.tool_calls and tools is not None:
                run.steps += 1
                messages.append({"role": "assistant", "content": reply.text, "tool_calls": reply.tool_calls})
                for call in reply.tool_calls:
                    key = f"{call.name} {json.dumps(call.args, sort_keys=True)}"
                    if key in seen:
                        text = f"(You already made this exact call. Its answer has not changed:)\n{seen[key]}"
                        record = {"tool": call.name, "args": call.args, "repeat": True}
                    else:
                        outcome = await tools.call(call)
                        text = outcome.text
                        if not outcome.is_error:
                            seen[key] = text
                        record = {"tool": call.name, "args": call.args, "is_error": outcome.is_error, "refused": outcome.refused}
                    run.tool_calls.append(record)
                    messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name, "content": text})
                if run.steps >= max_steps:
                    run.stopped = "step_limit"
                    messages.append(
                        {
                            "role": "user",
                            "content": "You have used all your tool calls. Stop investigating and give your answer now, "
                            "as the JSON object you were asked for, based on what you found.",
                        }
                    )
                    reply = await ask(offer_tools=False)
                    break
                reply = await ask(offer_tools=True)
            run.answer = reply.text
            run.data = extract_json(reply.text)
            if missing := _missing(run.data, required):
                messages.append({"role": "assistant", "content": reply.text})
                messages.append(
                    {
                        "role": "user",
                        "content": f"Your answer is missing {', '.join(missing)}. Reply with only the JSON object, "
                        "with every field you were asked for, and nothing else.",
                    }
                )
                reply = await ask(offer_tools=False)
                data = extract_json(reply.text)
                if not _missing(data, required):
                    run.answer, run.data = reply.text, data
                elif run.stopped == "answered":
                    run.stopped = "no_json"
        except LLMError as exc:
            run.stopped, run.error = "llm_error", str(exc)
        agent_span.set(steps=run.steps, stopped=run.stopped, tool_calls=len(run.tool_calls))
    return run
