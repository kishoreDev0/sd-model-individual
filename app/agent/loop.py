"""The agent loop, as a stream of trace events.

Design intent: **every decision is observable**. The loop yields an event before
it acts, not after, so the UI shows what is happening while the local model is
still grinding — which on a 15 W CPU is most of the wall-clock time.

What the agent is: a research assistant over this project's own data. It reads
the legal corpus and the scanners and writes a draft note. What it is not: an
executor. It has no tool that writes, approves, deploys, or classifies.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator

from sqlalchemy.orm import Session

from app.agent import events as ev
from app.agent import llm
from app.agent.tools import Tool, build_tools, render_result
from app.config import AppConfig

MAX_ITERATIONS = 6

SYSTEM_PROMPT = """You are a research assistant inside a private, two-person \
income-agent system. You help a human understand what the system currently sees \
and what its own ingested legal corpus says.

How to work:
- Use the tools. Do not answer from memory about what a rule says, what capital \
exists, or what strategies are available — look it up.
- Search the legal corpus before making any claim about legality.
- Cite the exact citation string of any passage you rely on.
- If the corpus is empty or a search returns nothing relevant, say so plainly. \
That is a useful answer. Do not fill the gap with recalled knowledge.

Hard limits, which you must respect:
- You do NOT decide whether anything is legal. Only a human-authored, \
lawyer-reviewed rule can do that. You may summarise what a passage says; you may \
not conclude that a strategy is permitted or prohibited.
- You do NOT produce numbers for the system to act on. Any figure you mention \
must come from a tool result, quoted as such.
- You cannot execute, approve, or move money. You have no tool that does.

Finish with a short note for the human: what you looked at, what it said, and \
what they still need to decide."""


def _tool_schemas(tools: dict[str, Tool]) -> list[dict]:
    return [t.schema() for t in tools.values()]


def run_agent(
    config: AppConfig, session: Session, question: str
) -> Iterator[ev.TraceEvent]:
    """Drive the local model over the project's tools, narrating every step."""
    started_at = time.perf_counter()
    tools = build_tools(config, session)

    health = llm.health()
    yield ev.log(f"local model: {health['model']} at {health['base_url']}")
    if not health["ok"]:
        yield ev.log(health.get("error") or "model not installed", "error")
        yield ev.error(
            f"Local model unavailable. {health.get('hint') or ''} "
            f"Nothing was sent anywhere else — this agent has no remote fallback."
        )
        return

    yield ev.started(health["model"], question)
    yield ev.step("Planning", "active", "Deciding which sources to consult")

    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]
    citations: list[dict] = []
    answer = ""

    for iteration in range(1, MAX_ITERATIONS + 1):
        yield ev.log(f"— turn {iteration}/{MAX_ITERATIONS} — model thinking")
        assistant_text = ""
        pending_calls: list[dict] = []

        try:
            for chunk in llm.chat(messages, tools=_tool_schemas(tools)):
                if chunk.thinking:
                    yield ev.thinking(chunk.thinking)
                if chunk.text:
                    assistant_text += chunk.text
                    yield ev.text(chunk.text)
                if chunk.tool_calls:
                    pending_calls.extend(chunk.tool_calls)
        except llm.LocalModelUnavailable as exc:
            yield ev.error(str(exc))
            return

        messages.append(
            {
                "role": "assistant",
                "content": assistant_text,
                **({"tool_calls": pending_calls} if pending_calls else {}),
            }
        )

        if not pending_calls:
            answer = assistant_text.strip()
            yield ev.step("Planning", "complete")
            break

        yield ev.step("Planning", "complete")
        yield ev.step(
            "Investigating",
            "active",
            f"{len(pending_calls)} tool call(s) on turn {iteration}",
        )

        for call in pending_calls:
            function = call.get("function") or {}
            name = function.get("name", "")
            arguments = function.get("arguments") or {}
            if isinstance(arguments, str):
                import json

                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    arguments = {}
            call_id = call.get("id") or uuid.uuid4().hex[:8]

            yield ev.tool_call(call_id, name, arguments)
            yield ev.log(f"tool {name}({', '.join(f'{k}={v!r}' for k, v in arguments.items())})")

            tool = tools.get(name)
            call_started = time.perf_counter()
            if tool is None:
                output = {
                    "error": f"no tool named {name!r}",
                    "available": sorted(tools),
                }
            else:
                try:
                    output = tool.run(**arguments)
                except TypeError as exc:
                    output = {"error": f"bad arguments for {name}: {exc}"}
                except Exception as exc:
                    output = {"error": f"{type(exc).__name__}: {exc}"}
            elapsed = time.perf_counter() - call_started

            # Collect citations so the UI can show what the answer rests on.
            for result in (output or {}).get("results", []) if isinstance(output, dict) else []:
                if result.get("citation") and result["citation"] not in {
                    c["citation"] for c in citations
                }:
                    citations.append(
                        {
                            "citation": result["citation"],
                            "source_url": result.get("source_url", ""),
                            "score": result.get("score"),
                        }
                    )

            yield ev.tool_result(call_id, name, output, elapsed)
            yield ev.log(f"  -> {name} finished in {elapsed:.1f}s")
            messages.append({"role": "tool", "content": render_result(output)})

        yield ev.step("Investigating", "complete")
    else:
        yield ev.log(f"stopped after {MAX_ITERATIONS} turns without a final answer", "warn")

    if citations:
        yield ev.sources(citations)
    yield ev.step("Drafting note", "complete", "For human review — not a determination")
    yield ev.finished(
        answer or "(the model produced no final text)",
        iteration,
        time.perf_counter() - started_at,
    )
