"""Local model client — Ollama only.

No hosted API, no key, no egress. If Ollama is not running, the agent reports
that plainly rather than falling back to anything remote.

Ollama's /api/chat streams NDJSON. With `tools` supplied, a chunk may carry
`message.tool_calls` instead of content.

Reasoning arrives one of two ways, and we handle both:

* **`message.thinking`** — current Ollama builds split reasoning into its own
  field. Measured on qwen3:4b here: 197 of 199 frames were `thinking` and
  exactly one was `content`. Reading only `content` means the stream looks dead
  for the entire reasoning phase, which is most of the wall clock.
* **`<think>…</think>` inside `message.content`** — older builds, and models
  Ollama does not recognise as reasoning models, inline it instead.

Both feed the same thinking-delta channel, so the UI shows live progress either
way and does not care which build is installed.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

DEFAULT_BASE_URL = "http://localhost:11434"
DEFAULT_MODEL = "qwen3:4b"


def base_url() -> str:
    return os.environ.get("OLLAMA_BASE_URL", DEFAULT_BASE_URL).rstrip("/")


def model_name() -> str:
    return os.environ.get("AGENT_LOCAL_MODEL", DEFAULT_MODEL)


class LocalModelUnavailable(RuntimeError):
    """Ollama is not reachable, or the model is not pulled."""


@dataclass
class Chunk:
    """One streamed piece: reasoning text, answer text, or a tool call."""

    thinking: str = ""
    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    done: bool = False


def health() -> dict:
    """Is the local runtime up, and is the configured model present?"""
    import httpx

    url, want = base_url(), model_name()
    try:
        response = httpx.get(f"{url}/api/tags", timeout=5.0)
        response.raise_for_status()
    except Exception as exc:
        return {
            "ok": False,
            "base_url": url,
            "model": want,
            "error": f"{type(exc).__name__}: {exc}",
            "hint": "Start Ollama, or set OLLAMA_BASE_URL.",
        }
    installed = [m["name"] for m in response.json().get("models", [])]
    return {
        "ok": want in installed,
        "base_url": url,
        "model": want,
        "installed": installed,
        "hint": None if want in installed else f"Run: ollama pull {want}",
    }


class _ThinkSplitter:
    """Splits a stream containing <think>…</think> into reasoning vs answer.

    Qwen3 emits reasoning inline. Tokens arrive in arbitrary fragments, so the
    tag can straddle a chunk boundary — this buffers just enough to avoid
    leaking a partial tag into the visible answer.
    """

    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self._buffer = ""
        self._inside = False

    def feed(self, piece: str) -> tuple[str, str]:
        """Return (thinking, text) extracted from this piece."""
        self._buffer += piece
        thinking_out, text_out = "", ""
        while self._buffer:
            marker = self.CLOSE if self._inside else self.OPEN
            index = self._buffer.find(marker)
            if index == -1:
                # Hold back anything that could be the start of a tag. `cut` is
                # clamped at 0 so a buffer shorter than the marker is retained
                # whole rather than sliced with a negative index.
                keep = max(len(marker) - 1, 0)
                cut = max(len(self._buffer) - keep, 0)
                emit, self._buffer = self._buffer[:cut], self._buffer[cut:]
                if self._inside:
                    thinking_out += emit
                else:
                    text_out += emit
                break
            emit = self._buffer[:index]
            if self._inside:
                thinking_out += emit
            else:
                text_out += emit
            self._buffer = self._buffer[index + len(marker) :]
            self._inside = not self._inside
        return thinking_out, text_out

    def flush(self) -> tuple[str, str]:
        rest, self._buffer = self._buffer, ""
        return (rest, "") if self._inside else ("", rest)


def chat(
    messages: list[dict],
    tools: list[dict] | None = None,
    *,
    temperature: float = 0.2,
    num_ctx: int = 8192,
    timeout: float = 900.0,
) -> Iterator[Chunk]:
    """Stream a turn from the local model."""
    import httpx

    payload: dict[str, Any] = {
        "model": model_name(),
        "messages": messages,
        "stream": True,
        "options": {"temperature": temperature, "num_ctx": num_ctx},
    }
    # Leave thinking ON. It looks like the expensive option and is not: measured
    # here on qwen3:4b with the Explore prompt, first tool call came at 67s with
    # thinking on versus 174s with it off. Disabling it does not stop the model
    # reasoning — it just relocates the reasoning into `content`, so you pay for
    # it twice: slower, and it lands in the answer the operator reads.
    # AGENT_THINK=0 exists to re-test that on another model, not as a speed-up.
    if os.environ.get("AGENT_THINK", "1").strip().lower() in {"0", "false", "no"}:
        payload["think"] = False
    if tools:
        payload["tools"] = tools

    splitter = _ThinkSplitter()
    try:
        with httpx.stream(
            "POST", f"{base_url()}/api/chat", json=payload, timeout=timeout
        ) as response:
            if response.status_code != 200:
                response.read()
                raise LocalModelUnavailable(
                    f"Ollama returned {response.status_code}: {response.text[:300]}"
                )
            for line in response.iter_lines():
                if not line.strip():
                    continue
                try:
                    frame = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if frame.get("error"):
                    raise LocalModelUnavailable(str(frame["error"]))
                message = frame.get("message") or {}
                calls = message.get("tool_calls") or []
                content = message.get("content") or ""
                # Server-split reasoning (current builds) and inline <think>
                # tags (older builds) both land in `thought`.
                thought = message.get("thinking") or ""
                inline_thought, visible = splitter.feed(content) if content else ("", "")
                thought += inline_thought
                if thought or visible or calls:
                    yield Chunk(thinking=thought, text=visible, tool_calls=calls)
                if frame.get("done"):
                    thought, visible = splitter.flush()
                    yield Chunk(thinking=thought, text=visible, done=True)
                    return
    except httpx.ConnectError as exc:
        raise LocalModelUnavailable(
            f"cannot reach Ollama at {base_url()} ({exc}). Is it running?"
        ) from exc
