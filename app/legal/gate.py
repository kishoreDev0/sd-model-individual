"""The legal gate.

Runs before the solver and again immediately before execution. Its contract:

* ``PROHIBITED``  -> hard block. No approval can unblock it.
* ``AMBIGUOUS`` / ``CONDITIONAL`` / ``UNREVIEWED`` -> blocked pending a recorded
  human approval. There is no auto-approval path, no confidence threshold that
  bypasses it, and no "assume clear if we can't tell".
* ``CLEAR`` -> may proceed, and only if a human-authored, lawyer-reviewed rule
  with a resolving citation said so.

The gate is fail-closed: a missing ruleset, an unparseable rule, an unknown
jurisdiction or an unresolvable citation all produce a *blocking* outcome.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import yaml

from app.config import LEGAL_DISCLAIMER, AppConfig
from app.legal.corpus import LegalCorpus
from app.models.enums import LegalStatus
from app.models.strategy import LegalAssessment, StrategySpec

DEFAULT_RULES_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "legal_rules.yaml"

# Statuses that can never be reached without a human in the loop.
BLOCKING_STATUSES = frozenset(
    {LegalStatus.CONDITIONAL, LegalStatus.AMBIGUOUS, LegalStatus.UNREVIEWED}
)


@dataclass(frozen=True)
class LegalRule:
    id: str
    jurisdiction: str
    status: LegalStatus
    scanner: str | None
    strategy_key_pattern: str | None
    conditions: tuple[str, ...]
    citations: tuple[str, ...]
    notes: str
    reviewed_by: str | None
    reviewed_at: datetime | None

    def matches(self, spec: StrategySpec) -> bool:
        if self.jurisdiction != spec.jurisdiction:
            return False
        if self.scanner is not None and self.scanner != spec.scanner:
            return False
        if self.strategy_key_pattern is not None:
            if not re.search(self.strategy_key_pattern, spec.strategy_key):
                return False
        return True


@dataclass(frozen=True)
class GateDecision:
    """Result of gating one strategy."""

    strategy_key: str
    person: str
    status: LegalStatus
    allowed_without_human: bool
    requires_human_review: bool
    hard_blocked: bool
    reason: str
    conditions: tuple[str, ...] = ()
    citations: tuple[str, ...] = ()
    rule_id: str | None = None
    disclaimer: str = LEGAL_DISCLAIMER

    def as_dict(self) -> dict:
        return {
            "strategy_key": self.strategy_key,
            "person": self.person,
            "status": self.status.value,
            "allowed_without_human": self.allowed_without_human,
            "requires_human_review": self.requires_human_review,
            "hard_blocked": self.hard_blocked,
            "reason": self.reason,
            "conditions": list(self.conditions),
            "citations": list(self.citations),
            "rule_id": self.rule_id,
            "disclaimer": self.disclaimer,
        }


class LegalGateError(RuntimeError):
    pass


@dataclass
class RulesetLoadResult:
    rules: list[LegalRule] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def load_ruleset(path: str | Path | None = None) -> RulesetLoadResult:
    path = Path(path or DEFAULT_RULES_PATH)
    result = RulesetLoadResult()
    if not path.exists():
        result.problems.append(f"ruleset file missing: {path}")
        return result
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        result.problems.append(f"ruleset is not valid YAML ({exc}); all strategies blocked")
        return result

    for i, entry in enumerate(raw.get("rules") or []):
        try:
            match = entry.get("match", {}) or {}
            reviewed_at = entry.get("reviewed_at")
            if isinstance(reviewed_at, str):
                reviewed_at = datetime.fromisoformat(reviewed_at)
            rule = LegalRule(
                id=str(entry["id"]),
                jurisdiction=str(entry["jurisdiction"]).upper(),
                status=LegalStatus(entry["status"]),
                scanner=match.get("scanner"),
                strategy_key_pattern=match.get("strategy_key_pattern"),
                conditions=tuple(entry.get("conditions") or ()),
                citations=tuple(entry.get("citations") or ()),
                notes=str(entry.get("notes", "")),
                reviewed_by=entry.get("reviewed_by"),
                reviewed_at=reviewed_at,
            )
        except (KeyError, ValueError) as exc:
            result.problems.append(f"rules[{i}] is unusable and was dropped: {exc}")
            continue

        if rule.status is LegalStatus.CLEAR and not rule.reviewed_by:
            result.problems.append(
                f"rule {rule.id!r} claims CLEAR with no reviewed_by; downgraded to AMBIGUOUS"
            )
            rule = LegalRule(**{**rule.__dict__, "status": LegalStatus.AMBIGUOUS})
        if rule.status is LegalStatus.CONDITIONAL and not rule.conditions:
            result.problems.append(
                f"rule {rule.id!r} is CONDITIONAL but lists no conditions; "
                f"downgraded to AMBIGUOUS"
            )
            rule = LegalRule(**{**rule.__dict__, "status": LegalStatus.AMBIGUOUS})
        if not rule.citations:
            result.problems.append(
                f"rule {rule.id!r} cites nothing; downgraded to AMBIGUOUS"
            )
            rule = LegalRule(**{**rule.__dict__, "status": LegalStatus.AMBIGUOUS})
        result.rules.append(rule)

    ids = [r.id for r in result.rules]
    for dupe in {i for i in ids if ids.count(i) > 1}:
        result.problems.append(f"duplicate rule id {dupe!r}")
    return result


class LegalGate:
    def __init__(
        self,
        config: AppConfig,
        corpus: LegalCorpus | None = None,
        ruleset_path: str | Path | None = None,
    ):
        self.config = config
        self.corpus = corpus
        loaded = load_ruleset(ruleset_path)
        self.rules = loaded.rules
        self.problems = loaded.problems

    # -- citation verification ---------------------------------------------
    def _citations_resolve(self, rule: LegalRule) -> bool:
        """A rule may only relax a strategy if its cited text is actually ingested."""
        if self.corpus is None:
            return False
        return all(self.corpus.has_citation(c) for c in rule.citations)

    # -- evaluation --------------------------------------------------------
    def evaluate(self, spec: StrategySpec) -> LegalAssessment:
        if spec.jurisdiction not in self.config.legal.jurisdictions:
            return LegalAssessment(
                status=LegalStatus.PROHIBITED,
                notes=(
                    f"jurisdiction {spec.jurisdiction} is not in the configured set "
                    f"{list(self.config.legal.jurisdictions)}; the agent has no legal "
                    f"basis to operate there"
                ),
            )

        matching = [r for r in self.rules if r.matches(spec)]
        if not matching:
            return LegalAssessment(
                status=LegalStatus.UNREVIEWED,
                notes=(
                    "no human-authored rule covers this strategy. Treated as strictly "
                    "as AMBIGUOUS: a human must review it before anything executes."
                ),
            )

        # Strictest match wins. Never pick the most permissive rule.
        severity = {
            LegalStatus.PROHIBITED: 4,
            LegalStatus.UNREVIEWED: 3,
            LegalStatus.AMBIGUOUS: 2,
            LegalStatus.CONDITIONAL: 1,
            LegalStatus.CLEAR: 0,
        }
        rule = max(matching, key=lambda r: severity[r.status])

        status = rule.status
        notes = rule.notes
        if status in (LegalStatus.CLEAR, LegalStatus.CONDITIONAL) and not self._citations_resolve(
            rule
        ):
            status = LegalStatus.AMBIGUOUS
            notes = (
                f"rule {rule.id!r} says {rule.status.value} but its citations "
                f"{list(rule.citations)} are not present in the ingested legal corpus, "
                f"so the claim is unverifiable. Downgraded. Original note: {rule.notes}"
            )

        return LegalAssessment(
            status=status,
            notes=notes,
            citations=rule.citations,
            reviewed_by=rule.reviewed_by,
            reviewed_at=rule.reviewed_at,
        )

    def decide(self, spec: StrategySpec, assessment: LegalAssessment | None = None) -> GateDecision:
        assessment = assessment or self.evaluate(spec)
        status = assessment.status

        if status is LegalStatus.PROHIBITED:
            return GateDecision(
                strategy_key=spec.strategy_key,
                person=spec.person,
                status=status,
                allowed_without_human=False,
                requires_human_review=False,
                hard_blocked=True,
                reason=f"PROHIBITED — cannot be approved by anyone. {assessment.notes}",
                citations=assessment.citations,
            )

        if status in BLOCKING_STATUSES or self.config.requires_human_review(status.value):
            conditions = ()
            for rule in (r for r in self.rules if r.matches(spec)):
                if rule.status is LegalStatus.CONDITIONAL:
                    conditions = rule.conditions
                    break
            return GateDecision(
                strategy_key=spec.strategy_key,
                person=spec.person,
                status=status,
                allowed_without_human=False,
                requires_human_review=True,
                hard_blocked=False,
                reason=(
                    f"{status.value} — blocked until a human approval is recorded. "
                    f"{assessment.notes}"
                ),
                conditions=conditions,
                citations=assessment.citations,
            )

        return GateDecision(
            strategy_key=spec.strategy_key,
            person=spec.person,
            status=status,
            allowed_without_human=True,
            requires_human_review=False,
            hard_blocked=False,
            reason=f"CLEAR per reviewed rule. {assessment.notes}",
            citations=assessment.citations,
        )

    def gate_all(self, specs: list[StrategySpec]) -> list[tuple[StrategySpec, GateDecision]]:
        out = []
        for spec in specs:
            assessment = self.evaluate(spec)
            decision = self.decide(spec, assessment)
            out.append((spec.model_copy(update={"legal": assessment}), decision))
        return out

    def health(self) -> dict:
        return {
            "rules_loaded": len(self.rules),
            "problems": self.problems,
            "corpus_attached": self.corpus is not None,
            "corpus_coverage": (
                self.corpus.coverage(self.config.legal.jurisdictions) if self.corpus else {}
            ),
            "fail_closed": True,
            "disclaimer": LEGAL_DISCLAIMER,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
