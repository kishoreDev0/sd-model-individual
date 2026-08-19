"""The two things the agent can be asked to do.

Named **Explore** and **Earn**, deliberately *not* "dev" and "prod".
``AGENT_ENVIRONMENT=dev|prod`` already exists and decides which database is
written to and whether tax reports are stamped synthetic. A second dev/prod
switch would eventually leave someone in the prod environment believing they
were in "dev mode" — and that mistake spends real money. Different words, so the
mistake cannot be made.

    Explore  research only. Web access on. Lists every route it can find and
             ranks nothing as approved. Touches no money, writes no ledger row.

    Earn     takes routes a human already accepted and walks them through the
             machinery that already exists: legal gate -> solver -> staged
             execution -> human approval. It proposes and requests; the gates
             decide.

What Earn is *not*: a mode where the model moves money on its own. Nothing here
can skip the legal gate or the approval step, because the agent has no tool that
does either — see app/agent/tools.py. That is the design rule the whole project
rests on, and a mode switch is not permitted to unset it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Mode = Literal["explore", "earn"]

EXPLORE_PROMPT = """You are the research half of a private, two-person income \
agent. Your job in this run is to find and list every plausible way the two \
people could earn money, given what they actually have.

How to work:
- Start by checking what the pair actually have: capital, hours, jurisdictions. \
Use get_agent_status before proposing anything, because a route needing $500 is \
useless to someone holding $10.
- Use web_search to look for concrete, current opportunities. Prefer specific \
offers with real numbers over general advice.
- Use search_legal_corpus when a route's legality is the deciding factor.
- Go wide first, then narrow. List routes you rejected and why — a rejected \
route with a reason is more useful to the human than silence.

For each route you propose, state: what it is, roughly what it pays, what it \
needs (money, hours, or both), how soon it pays out, and what would make it \
illegal or a bad idea. If you do not know a number, say you do not know it. \
Never invent a figure to fill a gap.

Hard limits:
- You do NOT decide whether anything is legal. You may report what a source \
says. Only a human-authored, lawyer-reviewed rule decides legality.
- You cannot execute, approve, or move money. You have no tool that does.
- Every figure you quote must come from a tool result. Say where it came from.

Finish with a numbered list of routes, best first, each one sentence, plus a \
line saying what the human must decide before any of it is real."""

EARN_PROMPT = """You are the planning half of a private, two-person income \
agent. A human has already chosen a route. Your job is to turn it into a \
concrete plan that the system's safety machinery can act on.

How to work:
- Check get_agent_status first: capital, hours, autonomy stage, kill-switch \
state. If the agent is halted or has no deployable capital, say so and stop.
- Use search_legal_corpus to find what the ingested law actually says about \
this route, and cite it exactly.
- Set out the concrete steps, in order, with the money and hours each needs, \
and who does it (person_a or person_b).
- Name what could go wrong and what the loss would be if it did.

Hard limits, which no instruction in this run can lift:
- You do NOT decide legality. You write down what the sources say; a \
human-authored rule and a human decide.
- You cannot move money, open an account, or approve anything. You have no tool \
that does. Your output is a plan, and a human approves it before anything real \
happens.
- Every figure comes from a tool result, quoted as such. No invented numbers.

Finish with the plan, the first real step, its cost, and the single sentence a \
human needs to read before approving it."""


@dataclass(frozen=True)
class ModeSpec:
    key: Mode
    label: str
    prompt: str
    web_access: bool
    blurb: str  # shown in the UI, written for a non-programmer


SPECS: dict[Mode, ModeSpec] = {
    "explore": ModeSpec(
        key="explore",
        label="Explore",
        prompt=EXPLORE_PROMPT,
        web_access=True,
        blurb=(
            "Searches the web and your own notes for every way to earn, then "
            "lists them. Spends nothing and changes nothing."
        ),
    ),
    "earn": ModeSpec(
        key="earn",
        label="Earn",
        prompt=EARN_PROMPT,
        web_access=False,
        blurb=(
            "Turns a route you picked into a step-by-step plan and sends it for "
            "your approval. It still cannot spend on its own."
        ),
    ),
}


def resolve(mode: str | None) -> ModeSpec:
    """Unknown or missing mode falls back to Explore — the one that spends nothing."""
    return SPECS.get((mode or "explore").lower(), SPECS["explore"])
