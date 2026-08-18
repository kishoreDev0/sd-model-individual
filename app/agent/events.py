"""Trace events emitted by the local-model agent.

The UI renders these directly, so the vocabulary here *is* the UI contract:
every step the model takes has to be expressible as one of these, or it happens
invisibly — which defeats the point.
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
    "sources",  # corpus citations the run relied on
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


def started(model: str, question: str) -> TraceEvent:
    return TraceEvent("run.started", {"model": model, "question": question})


def step(label: str, status: str, description: str = "") -> TraceEvent:
    """status: pending | active | complete — matches ChainOfThoughtStep."""
    return TraceEvent("step", {"label": label, "status": status, "description": description})


def thinking(delta: str) -> TraceEvent:
    return TraceEvent("model.thinking", {"delta": delta})


def text(delta: str) -> TraceEvent:
    return TraceEvent("model.text", {"delta": delta})


def tool_call(call_id: str, name: str, arguments: dict) -> TraceEvent:
    return TraceEvent("tool.call", {"id": call_id, "name": name, "input": arguments})


def tool_result(call_id: str, name: str, output: Any, seconds: float) -> TraceEvent:
    return TraceEvent(
        "tool.result", {"id": call_id, "name": name, "output": output, "seconds": round(seconds, 2)}
    )


def sources(items: list[dict]) -> TraceEvent:
    return TraceEvent("sources", {"items": items})


def log(line: str, level: str = "info") -> TraceEvent:
    return TraceEvent("log", {"line": line, "level": level})


def finished(summary: str, iterations: int, seconds: float) -> TraceEvent:
    return TraceEvent(
        "run.finished",
        {"summary": summary, "iterations": iterations, "seconds": round(seconds, 2)},
    )


def error(message: str) -> TraceEvent:
    return TraceEvent("run.error", {"message": message})
