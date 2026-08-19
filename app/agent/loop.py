"""The agent loop, as a stream of trace events.

Design intent: **every decision is observable**. The loop yields an event before
it acts, not after, so the UI shows what is happening while the local model is
still grinding — which on a 15 W CPU is most of the wall-clock time.

Every event is narrated twice: a structured payload for the Detailed view, and
one plain sentence for an operator who does not read JSON. See app/agent/events.py.

What the agent is: a researcher and planner over this project's data, plus the
open web in Explore mode. What it is not: an executor. It has no tool that
writes, approves, deploys, or classifies legality — in either mode.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
import uuid
from collections.abc import Callable, Iterator

from sqlalchemy.orm import Session

from app.agent import events as ev
from app.agent import llm, modes
from app.agent.tools import Tool, build_tools, render_result
from app.config import AppConfig

MAX_ITERATIONS = 8

# A turn costs ~6 minutes on this CPU, so an 8-turn run can reach 45 minutes and
# a bare iteration cap is not a usable bound. The wall-clock budget is: at 60% of
# it the tools are taken away, which forces the model to answer with what it has
# instead of starting another search it cannot finish. A short, sourced answer
# beats a perfect one the operator never sees.
#
# The deadline is checked *inside* the streaming loop, not only between turns.
# Checking only at turn boundaries is useless here: one observed turn ran 780s
# against a 240s budget, because the budget was never re-examined while that
# single turn was in flight.
DEFAULT_BUDGET_SECONDS = 900.0
WRAP_UP_FRACTION = 0.6

WRAP_UP_NUDGE = (
    "You are out of time. Do not call any more tools. Answer now using only what "
    "you have already found, and say plainly which parts you could not check."
)

# One plain sentence per tool, so Simple view never shows a bare function name.
# A tool without an entry here still works; it just narrates less warmly.
TOOL_NARRATION: dict[str, str] = {
    "web_search": "Searching the web for {query}",
    "search_legal_corpus": "Looking through the legal notes for {query}",
    "read_corpus_document": "Reading {citation} in full",
    "list_scanned_strategies": "Checking what opportunities are on file",
    "get_agent_status": "Checking how much money and time are available",
}


def _narrate_call(name: str, arguments: dict) -> str:
    template = TOOL_NARRATION.get(name)
    if not template:
        return f"Running {name.replace('_', ' ')}"
    try:
        text = template.format(**{k: str(v) for k, v in arguments.items()})
    except KeyError:
        return f"Running {name.replace('_', ' ')}"
    return text[:160] + ("…" if len(text) > 160 else "")


def _narrate_result(name: str, output: object, seconds: float) -> str:
    """Say what came back, in the terms a non-programmer cares about: how many,
    and whether it is trustworthy."""
    if not isinstance(output, dict):
        return f"Done ({seconds:.0f}s)"
    if "error" in output:
        return f"That didn't work: {str(output['error'])[:120]}"
    if output.get("available") is False:
        return str(output.get("note", "Not available"))[:160]

    results = output.get("results")
    if isinstance(results, list):
        if not results:
            return "Found nothing — so there is nothing to report here"
        plural = "" if len(results) == 1 else "s"
        return f"Found {len(results)} result{plural} ({seconds:.0f}s)"
    if name == "get_agent_status":
        capital = (output.get("capital") or {}).get("deployable")
        return f"Available to deploy: ${capital}" if capital is not None else "Got the status"
    if name == "list_scanned_strategies":
        found = len(output.get("strategies") or [])
        return f"{found} opportunity(s) currently on file"
    return f"Done ({seconds:.0f}s)"


def _parse_arguments(raw: object) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _tool_schemas(tools: dict[str, Tool]) -> list[dict]:
    return [t.schema() for t in tools.values()]


HEARTBEAT_SECONDS = 5.0


def _with_heartbeat(
    make_iter: Callable[[], Iterator], every: float = HEARTBEAT_SECONDS
) -> Iterator[tuple[str, object]]:
    """Yield ``("chunk", x)`` as they arrive, ``("wait", None)`` while nothing does.

    Prompt prefill on a CPU-only box runs ~55s before the model emits its first
    token. Without this the SSE connection sits silent for that whole stretch,
    which reads as a hang and trips client read timeouts. The producer runs on a
    thread so the generator can keep talking while it blocks.
    """
    mailbox: queue.Queue[tuple[str, object]] = queue.Queue()

    def produce() -> None:
        try:
            for item in make_iter():
                mailbox.put(("chunk", item))
        except Exception as exc:  # re-raised on the consuming side
            mailbox.put(("error", exc))
        finally:
            mailbox.put(("done", None))

    # Daemon: if the client disconnects mid-turn we abandon this thread rather
    # than holding the worker open for a model that may still have minutes to go.
    threading.Thread(target=produce, daemon=True).start()

    while True:
        try:
            kind, payload = mailbox.get(timeout=every)
        except queue.Empty:
            yield ("wait", None)
            continue
        if kind == "done":
            return
        if kind == "error":
            raise payload  # type: ignore[misc]
        yield ("chunk", payload)


def run_agent(
    config: AppConfig, session: Session, question: str, mode: str = "explore"
) -> Iterator[ev.TraceEvent]:
    """Drive the local model over the project's tools, narrating every step."""
    started_at = time.perf_counter()
    spec = modes.resolve(mode)
    tools = build_tools(config, session, web_access=spec.web_access)

    health = llm.health()
    yield ev.log(f"local model: {health['model']} at {health['base_url']}")
    yield ev.log(f"mode={spec.key} web_access={spec.web_access} tools={sorted(tools)}")

    if not health["ok"]:
        yield ev.log(health.get("error") or "model not installed", "error")
        yield ev.error(
            f"Local model unavailable. {health.get('hint') or ''} "
            f"Nothing was sent anywhere else — this agent has no remote fallback.",
            plain=(
                "The AI model on this computer isn't running, so nothing happened. "
                + (health.get("hint") or "Start Ollama and try again.")
            ),
        )
        return

    yield ev.started(
        health["model"],
        question,
        spec.key,
        plain=(
            f"Starting in {spec.label} mode. {spec.blurb}"
            + (" Web searches leave this computer." if spec.web_access else "")
        ),
    )
    yield ev.step(
        "Planning", "active", "Deciding which sources to consult",
        plain="Working out where to look first.",
    )

    messages: list[dict] = [
        {"role": "system", "content": spec.prompt},
        {"role": "user", "content": question},
    ]
    citations: list[dict] = []
    tool_log: list[dict] = []
    answer = ""
    iteration = 0

    budget = float(os.environ.get("AGENT_RUN_BUDGET_S", DEFAULT_BUDGET_SECONDS))
    wrap_up_at = budget * WRAP_UP_FRACTION
    wrapping_up = False

    for iteration in range(1, MAX_ITERATIONS + 1):
        elapsed = time.perf_counter() - started_at

        if elapsed > budget:
            yield ev.log(f"budget of {budget:.0f}s spent — stopping", "warn")
            break

        # Past the wrap-up mark, withdraw the tools. Asking the model to stop
        # searching is unreliable; removing the option is not.
        if not wrapping_up and elapsed > wrap_up_at:
            wrapping_up = True
            messages.append({"role": "user", "content": WRAP_UP_NUDGE})
            yield ev.log(f"{elapsed:.0f}s elapsed — asking for an answer now", "warn")
            yield ev.step(
                "Wrapping up",
                "active",
                f"{elapsed:.0f}s of {budget:.0f}s used",
                plain="Time is nearly up — writing up what it found so far.",
            )

        turn_tools = [] if wrapping_up else _tool_schemas(tools)
        yield ev.log(
            f"— turn {iteration}/{MAX_ITERATIONS} — model thinking "
            f"({elapsed:.0f}s/{budget:.0f}s, {len(turn_tools)} tools)"
        )
        assistant_text = ""
        pending_calls: list[dict] = []

        turn_started = time.perf_counter()
        spoke = False
        timed_out = False
        try:
            for kind, payload in _with_heartbeat(
                lambda: llm.chat(messages, tools=turn_tools)
            ):
                # Enforced here, on every chunk and every heartbeat, so a single
                # long turn cannot outlive the whole run's budget.
                run_elapsed = time.perf_counter() - started_at
                if run_elapsed > budget:
                    timed_out = True
                    yield ev.log(
                        f"budget of {budget:.0f}s spent mid-turn — cutting the turn short",
                        "warn",
                    )
                    break

                if kind == "wait":
                    waited = time.perf_counter() - turn_started
                    yield ev.log(
                        f"  …{waited:.0f}s ({run_elapsed:.0f}s/{budget:.0f}s) — "
                        + ("generating" if spoke else "reading the question (prefill)")
                    )
                    continue

                chunk = payload
                if chunk.thinking:
                    spoke = True
                    yield ev.thinking(chunk.thinking)
                if chunk.text:
                    spoke = True
                    assistant_text += chunk.text
                    yield ev.text(chunk.text)
                if chunk.tool_calls:
                    pending_calls.extend(chunk.tool_calls)
        except llm.LocalModelUnavailable as exc:
            yield ev.error(
                str(exc),
                plain="Lost contact with the AI model on this computer. Nothing was changed.",
            )
            return

        if timed_out:
            # Abandon this turn's partial output rather than feed a truncated
            # assistant message back into the conversation.
            answer = assistant_text.strip()
            break

        messages.append(
            {
                "role": "assistant",
                "content": assistant_text,
                **({"tool_calls": pending_calls} if pending_calls else {}),
            }
        )

        if not pending_calls:
            answer = assistant_text.strip()
            yield ev.step("Planning", "complete", plain="Finished looking things up.")
            break

        yield ev.step("Planning", "complete")
        yield ev.step(
            "Investigating",
            "active",
            f"{len(pending_calls)} tool call(s) on turn {iteration}",
            plain=f"Checking {len(pending_calls)} source(s).",
        )

        for call in pending_calls:
            function = call.get("function") or {}
            name = function.get("name", "")
            arguments = _parse_arguments(function.get("arguments") or {})
            call_id = call.get("id") or uuid.uuid4().hex[:8]

            tool_log.append({"name": name, "arguments": arguments})
            yield ev.tool_call(call_id, name, arguments, plain=_narrate_call(name, arguments))
            yield ev.log(
                f"tool {name}({', '.join(f'{k}={v!r}' for k, v in arguments.items())})"
            )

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

            # Collect provenance so the UI can show what the answer rests on —
            # legal citations and web pages alike.
            if isinstance(output, dict):
                for result in output.get("results") or []:
                    if not isinstance(result, dict):
                        continue
                    label = result.get("citation") or result.get("title")
                    url = result.get("source_url") or result.get("url", "")
                    if label and label not in {c["citation"] for c in citations}:
                        citations.append(
                            {
                                "citation": label,
                                "source_url": url,
                                "score": result.get("score"),
                            }
                        )

            yield ev.tool_result(
                call_id, name, output, elapsed, plain=_narrate_result(name, output, elapsed)
            )
            yield ev.log(f"  -> {name} finished in {elapsed:.1f}s")
            messages.append({"role": "tool", "content": render_result(output)})

        yield ev.step("Investigating", "complete")
    else:
        yield ev.log(
            f"stopped after {MAX_ITERATIONS} turns without a final answer", "warn"
        )

    if citations:
        yield ev.sources(citations)

    if spec.key == "explore":
        closing_step, closing_plain = (
            "Listing the options",
            "Wrote up the options found. Nothing has been started or paid for.",
        )
    else:
        closing_step, closing_plain = (
            "Drafting the plan",
            "Wrote a draft plan. Nothing happens until you approve it.",
        )

    total = time.perf_counter() - started_at
    ran_out = total > budget

    if not answer:
        # Never end on silence. Say what it managed and what it did not, so an
        # empty result is legible instead of looking like a crash.
        checked = ", ".join(dict.fromkeys(t["name"] for t in tool_log)) or "nothing"
        answer = (
            f"Ran out of time after {total:.0f}s before writing an answer.\n\n"
            f"It did check: {checked}.\n\n"
            "Nothing was started or paid for. Try a narrower question, or raise "
            "AGENT_RUN_BUDGET_S to give it longer."
        )
        closing_plain = (
            f"Ran out of time after {total / 60:.0f} minutes without finishing. "
            "Nothing was started or paid for."
        )
    elif ran_out:
        closing_plain = f"{closing_plain} It ran out of time, so this is partial."

    yield ev.step(
        closing_step, "complete", "For human review — not a determination", plain=closing_plain
    )
    yield ev.finished(answer, iteration, total, plain=closing_plain)
