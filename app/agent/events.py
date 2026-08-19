"""Trace events emitted by the local-model agent.

The UI renders these directly, so the vocabulary here *is* the UI contract:
every step the model takes has to be expressible as one of these, or it happens
invisibly — which defeats the point.

Every event carries two descriptions of the same moment:

* the structured payload (tool arguments, raw JSON, timings) for **Detailed**
  view, and
* ``plain`` — one sentence of ordinary English for **Simple** view.

Simple view renders *only* events that carry ``plain``. That is deliberate:
adding an event without a plain sentence hides it from a non-technical operator,
so writing the sentence is part of adding the event, not an afterthought.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

EventType = Literal[
    "run.started",
    "step",  # a named stage: planning / searching / reading / drafting
    "model.thinking",  # reasoning delta (Qwen3 emits <think> blocks)
    "model.text",  # assistant text delta
    "tool.call",  # about to run a tool, with its input
    "tool.result",  # tool returned
    "sources",  # citations the run relied on
    "candidates",  # income ideas the run surfaced, for human review
    "log",  # raw line for the terminal pane
    "run.finished",
    "run.error",
]


@dataclass
class TraceEvent:
    type: EventType
    data: dict[str, Any] = field(default_factory=dict)
    at: str = ""

    def __post_init__(self) -> None:
        if not self.at:
            self.at = datetime.now(timezone.utc).isoformat()

    def sse(self) -> str:
        """Server-sent-event framing. One JSON object per event."""
        payload = json.dumps({"type": self.type, "at": self.at, **self.data})
        return f"data: {payload}\n\n"


def started(model: str, question: str, mode: str, plain: str) -> TraceEvent:
    return TraceEvent(
        "run.started",
        {"model": model, "question": question, "mode": mode, "plain": plain},
    )


def step(label: str, status: str, description: str = "", plain: str = "") -> TraceEvent:
    """status: pending | active | complete — matches ChainOfThoughtStep."""
    return TraceEvent(
        "step",
        {"label": label, "status": status, "description": description, "plain": plain},
    )


def thinking(delta: str) -> TraceEvent:
    # No plain text: raw reasoning is Detailed-only by design. Simple view says
    # "thinking" via the active step instead of streaming half-formed thoughts.
    return TraceEvent("model.thinking", {"delta": delta})


def text(delta: str) -> TraceEvent:
    return TraceEvent("model.text", {"delta": delta})


def tool_call(call_id: str, name: str, arguments: dict, plain: str) -> TraceEvent:
    return TraceEvent(
        "tool.call", {"id": call_id, "name": name, "input": arguments, "plain": plain}
    )


def tool_result(
    call_id: str, name: str, output: Any, seconds: float, plain: str
) -> TraceEvent:
    return TraceEvent(
        "tool.result",
        {
            "id": call_id,
            "name": name,
            "output": output,
            "seconds": round(seconds, 2),
            "plain": plain,
        },
    )


def sources(items: list[dict]) -> TraceEvent:
    plural = "" if len(items) == 1 else "s"
    return TraceEvent(
        "sources",
        {"items": items, "plain": f"Relied on {len(items)} source{plural}."},
    )


def candidates(items: list[dict], plain: str) -> TraceEvent:
    """Income ideas surfaced for a human to accept or reject."""
    return TraceEvent("candidates", {"items": items, "plain": plain})


def log(line: str, level: str = "info") -> TraceEvent:
    # Terminal lines are Detailed-only: they are the raw log, and duplicating
    # them into Simple view is exactly the noise Simple view exists to remove.
    return TraceEvent("log", {"line": line, "level": level})


def finished(summary: str, iterations: int, seconds: float, plain: str) -> TraceEvent:
    return TraceEvent(
        "run.finished",
        {
            "summary": summary,
            "iterations": iterations,
            "seconds": round(seconds, 2),
            "plain": plain,
        },
    )


def error(message: str, plain: str = "") -> TraceEvent:
    return TraceEvent(
        "run.error", {"message": message, "plain": plain or "Something went wrong."}
    )
