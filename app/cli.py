"""Operator CLI.

Live execution lives here and only here — never behind an HTTP request — so a
stray POST cannot deploy capital. ``cycle --live`` additionally requires an
explicit ``--stage`` and types out exactly what it is about to do before the
approval gate blocks on a human.

    python -m app.cli status
    python -m app.cli scan
    python -m app.cli bootstrap-capital --funded-by "K + partner"
    python -m app.cli cycle                      # dry run, the default
    python -m app.cli cycle --live --stage STAGED
    python -m app.cli approvals list
    python -m app.cli approvals decide <id> --approve --by "K" --result amount_usd=1.50
    python -m app.cli killswitch check
    python -m app.cli killswitch fire --by "K" --reason "abandoning the experiment"
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal

from app import environment
from app.config import get_config
from app.db import session_scope
from app.execution.approval import ApprovalGate
from app.killswitch.actions import confirm_close, confirm_withdrawal
from app.killswitch.daemon import KillSwitchDaemon
from app.killswitch.state import clear_halt, is_halted
from app.legal.corpus import LegalCorpus
from app.legal.gate import LegalGate
from app.models.enums import ExecutionStage, KillSwitchTrigger
from app.orchestrator import Orchestrator, bootstrap_capital
from app.scanners.registry import run_all
from app.secrets_store import SecretsStore
from app.tax.estimator import build_tax_report

# Deliberately different per environment: muscle memory from a dev run must not
# carry you through the production prompt.
CONFIRM_PHRASE_BY_ENV = {
    "prod": "I UNDERSTAND THIS MOVES REAL MONEY",
    "dev": "DEV RUN, NO REAL MONEY",
}


def _out(payload) -> None:
    print(json.dumps(payload, indent=2, default=str))


def _kv(pairs: list[str] | None) -> dict:
    out: dict = {}
    for item in pairs or []:
        if "=" not in item:
            raise SystemExit(f"--result expects key=value, got {item!r}")
        key, value = item.split("=", 1)
        out[key] = value
    return out


# ------------------------------------------------------------------ commands --
def cmd_status(args) -> int:
    config = get_config()
    with session_scope() as session:
        orch = Orchestrator(config, session, legal_gate=LegalGate(config, LegalCorpus(session)))
        _out(orch.status())
    return 0


def cmd_env(args) -> int:
    """Show which environment this process is, and who owns the database.

    Exits non-zero on a cross-environment mismatch: a diagnostic that quietly
    prints ``mismatch: true`` and succeeds is too easy to miss in a script.
    """
    with session_scope() as session:
        if args.claim:
            environment.claim(session, claimed_by_whom=args.claim, note=args.note or "")
        described = environment.describe(session)
        _out(described)
        if described.get("mismatch"):
            print(
                f"REFUSED: this database belongs to the "
                f"{described['database_claimed_by']!r} deployment but this process is "
                f"{described['environment']!r}. Point DATABASE_URL elsewhere.",
                file=sys.stderr,
            )
            return 1
    return 0


def cmd_scan(args) -> int:
    config = get_config()
    with session_scope() as session:
        from app.ledger import CapitalLedgerRepo

        results = run_all(config, CapitalLedgerRepo(session).deployable())
    _out([r.summary() for r in results])
    return 0


def cmd_bootstrap(args) -> int:
    config = get_config()
    with session_scope() as session:
        try:
            _out(bootstrap_capital(config, session, funded_by=args.funded_by))
        except ValueError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
    return 0


def cmd_cycle(args) -> int:
    config = get_config()
    stage = ExecutionStage(args.stage)

    if args.live:
        if stage is ExecutionStage.DRY_RUN:
            print("--live requires an explicit --stage other than DRY_RUN", file=sys.stderr)
            return 2
        try:
            config.assert_ready_for_execution()
        except Exception as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        env = environment.current()
        phrase = CONFIRM_PHRASE_BY_ENV[env]
        print("=" * 72)
        print(f"LIVE EXECUTION REQUESTED — environment {env.upper()}, stage {stage.value}")
        if env == environment.DEV:
            print(
                "This is a DEV run. No real money moves, but every amount you report\n"
                "will be written to the dev ledger as if it had. Nothing here is a\n"
                "financial record."
            )
        else:
            print("THIS MOVES REAL MONEY from real accounts belonging to real people.")
        print("Every execution will still block on a recorded human approval.")
        print("Hard first-deployment ceiling: $3 (code constant, config cannot raise it)")
        print("=" * 72)
        if not sys.stdin.isatty():
            print(
                "refused: --live needs an interactive terminal so a human can confirm",
                file=sys.stderr,
            )
            return 1
        typed = input(f"Type exactly '{phrase}' to continue: ")
        if typed.strip() != phrase:
            print("aborted — phrase did not match", file=sys.stderr)
            return 1

    with session_scope() as session:
        orch = Orchestrator(
            config,
            session,
            legal_gate=LegalGate(config, LegalCorpus(session)),
            audit_log_reviewed=args.i_have_reviewed_the_audit_log,
        )
        report = orch.run_cycle(live=args.live, stage=stage)
        _out(report.as_dict())
    return 0


def cmd_approvals_list(args) -> int:
    with session_scope() as session:
        gate = ApprovalGate(session)
        _out(
            [
                {
                    "id": a.id,
                    "kind": a.subject_kind,
                    "subject": a.subject_id,
                    "person": a.person,
                    "summary": a.summary,
                    "must_report": (a.details or {}).get("must_report"),
                    "created_at": a.created_at,
                }
                for a in gate.pending()
            ]
        )
    return 0


def cmd_approvals_decide(args) -> int:
    if args.approve == args.reject:
        print("choose exactly one of --approve / --reject", file=sys.stderr)
        return 2
    with session_scope() as session:
        gate = ApprovalGate(session)
        try:
            approval = gate.decide(
                args.approval_id,
                approve=args.approve,
                decided_by=args.by,
                note=args.note or "",
                result=_kv(args.result) or None,
            )
        except (KeyError, ValueError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        _out({"id": approval.id, "status": approval.status, "decided_by": approval.decided_by})
    return 0


def cmd_ks_check(args) -> int:
    config = get_config()
    with session_scope() as session:
        daemon = KillSwitchDaemon(config, session)
        _out({"halted": is_halted(session), "conditions": daemon.evaluate().as_dict()})
    return 0


def cmd_ks_watch(args) -> int:  # pragma: no cover - operational loop
    config = get_config()
    with session_scope() as session:
        daemon = KillSwitchDaemon(config, session)
        print(f"kill switch watching every {args.interval}s; ctrl-c to stop")
        daemon.run_forever(interval_s=args.interval)
    return 0


def cmd_ks_fire(args) -> int:
    config = get_config()
    with session_scope() as session:
        daemon = KillSwitchDaemon(config, session)
        report = daemon.fire(KillSwitchTrigger.MANUAL)
        _out({"fired_by": args.by, "reason": args.reason, **report.as_dict()})
    return 0


def cmd_ks_confirm_close(args) -> int:
    with session_scope() as session:
        confirm_close(
            session, person=args.person, amount_usd=Decimal(args.amount), ref=args.ref
        )
    print("recorded")
    return 0


def cmd_ks_confirm_withdrawal(args) -> int:
    with session_scope() as session:
        confirm_withdrawal(
            session,
            person=args.person,
            amount_usd=Decimal(args.amount),
            bucket=args.bucket,
            ref=args.ref,
        )
    print("recorded")
    return 0


def cmd_ks_clear(args) -> int:
    with session_scope() as session:
        clear_halt(session, cleared_by=args.by, note=args.note)
    print("halt cleared")
    return 0


def cmd_secrets_put(args) -> int:
    store = SecretsStore()
    value = args.value
    if value is None:
        if sys.stdin.isatty():
            import getpass

            value = getpass.getpass(f"value for {args.name}: ")
        else:
            value = sys.stdin.read().strip()
    record = store.put(
        args.name, value, provider=args.provider, revocation_url=args.revocation_url
    )
    _out({"name": record.name, "provider": record.provider, "active": record.active})
    return 0


def cmd_secrets_list(args) -> int:
    _out(SecretsStore().audit())
    return 0


def cmd_secrets_revoke_all(args) -> int:
    revoked = SecretsStore().revoke_all()
    _out(
        {
            "revoked_locally": [r.name for r in revoked],
            "still_do_this_by_hand": [
                f"{r.name} at {r.revocation_url}" for r in revoked
            ],
        }
    )
    return 0


def cmd_legal_ingest(args) -> int:
    with session_scope() as session:
        doc = LegalCorpus(session).ingest_file(
            args.path,
            jurisdiction=args.jurisdiction,
            citation=args.citation,
            source_url=args.source_url,
            supplied_by=args.supplied_by,
        )
        _out({"id": doc.id, "citation": doc.citation, "checksum": doc.checksum})
    return 0


def cmd_tax_report(args) -> int:
    config = get_config()
    with session_scope() as session:
        _out(build_tax_report(config, session))
    return 0


# -------------------------------------------------------------------- parser --
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser("app.cli", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status").set_defaults(func=cmd_status)
    sub.add_parser("scan").set_defaults(func=cmd_scan)

    p = sub.add_parser("env", help="show/claim the deployment environment")
    p.add_argument("--claim", metavar="WHO", help="claim this database for AGENT_ENVIRONMENT")
    p.add_argument("--note")
    p.set_defaults(func=cmd_env)

    p = sub.add_parser("bootstrap-capital", help="seed the ledger with real starting capital")
    p.add_argument("--funded-by", required=True)
    p.set_defaults(func=cmd_bootstrap)

    p = sub.add_parser("cycle", help="run one weekly cycle (dry run by default)")
    p.add_argument("--live", action="store_true", help="actually execute (still needs approval)")
    p.add_argument(
        "--stage",
        default=ExecutionStage.DRY_RUN.value,
        choices=[s.value for s in ExecutionStage],
    )
    p.add_argument(
        "--i-have-reviewed-the-audit-log",
        action="store_true",
        help="the ONLY way to lower approve_every_execution, and only after the "
        "mandatory weeks have passed",
    )
    p.set_defaults(func=cmd_cycle)

    ap = sub.add_parser("approvals").add_subparsers(dest="sub", required=True)
    ap.add_parser("list").set_defaults(func=cmd_approvals_list)
    d = ap.add_parser("decide")
    d.add_argument("approval_id")
    d.add_argument("--approve", action="store_true")
    d.add_argument("--reject", action="store_true")
    d.add_argument("--by", required=True, help="your name — decisions are attributed")
    d.add_argument("--note")
    d.add_argument(
        "--result",
        action="append",
        help="key=value observed outcome, e.g. amount_usd=1.50 (repeatable)",
    )
    d.set_defaults(func=cmd_approvals_decide)

    ks = sub.add_parser("killswitch").add_subparsers(dest="sub", required=True)
    ks.add_parser("check").set_defaults(func=cmd_ks_check)
    w = ks.add_parser("watch")
    w.add_argument("--interval", type=float, default=300.0)
    w.set_defaults(func=cmd_ks_watch)
    f = ks.add_parser("fire")
    f.add_argument("--by", required=True)
    f.add_argument("--reason", required=True)
    f.set_defaults(func=cmd_ks_fire)
    c = ks.add_parser("confirm-close")
    c.add_argument("--person", required=True)
    c.add_argument("--amount", required=True)
    c.add_argument("--ref", required=True)
    c.set_defaults(func=cmd_ks_confirm_close)
    cw = ks.add_parser("confirm-withdrawal")
    cw.add_argument("--person", required=True)
    cw.add_argument("--amount", required=True)
    cw.add_argument("--bucket", default="DEPLOYABLE", choices=["DEPLOYABLE", "TAX_RESERVE"])
    cw.add_argument("--ref", required=True)
    cw.set_defaults(func=cmd_ks_confirm_withdrawal)
    cl = ks.add_parser("clear-halt")
    cl.add_argument("--by", required=True)
    cl.add_argument("--note", required=True)
    cl.set_defaults(func=cmd_ks_clear)

    sec = sub.add_parser("secrets").add_subparsers(dest="sub", required=True)
    sp = sec.add_parser("put")
    sp.add_argument("name")
    sp.add_argument("--provider", required=True)
    sp.add_argument(
        "--revocation-url", required=True, help="where a human goes to kill this key"
    )
    sp.add_argument("--value", help="omit to be prompted / read stdin")
    sp.set_defaults(func=cmd_secrets_put)
    sec.add_parser("list").set_defaults(func=cmd_secrets_list)
    sec.add_parser("revoke-all").set_defaults(func=cmd_secrets_revoke_all)

    lg = sub.add_parser("legal").add_subparsers(dest="sub", required=True)
    li = lg.add_parser("ingest-file")
    li.add_argument("path")
    li.add_argument("--jurisdiction", required=True)
    li.add_argument("--citation", required=True)
    li.add_argument("--source-url", required=True)
    li.add_argument("--supplied-by", required=True)
    li.set_defaults(func=cmd_legal_ingest)

    tx = sub.add_parser("tax").add_subparsers(dest="sub", required=True)
    tx.add_parser("report").set_defaults(func=cmd_tax_report)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
