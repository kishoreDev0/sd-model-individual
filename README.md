# Autonomous Income Agent

A private, two-person income-generation agent. Not a product, not multi-tenant,
no public surface. It scans for real opportunities, holds everything at a legal
gate, solves a capital/time allocation, and executes only through staged,
human-approved steps — with a kill switch that can be tested before it is trusted.

> **Read this before anything else.** Out of the box this system moves **no
> money** and produces **no strategies**. That is correct, not broken. It has no
> bank, broker, or exchange integration, and no legal rules are loaded, so every
> opportunity resolves to `UNREVIEWED` and every execution is a dry run. Making
> it do something real means *you* supplying verified offers, verified legal
> text, and provider credentials — and reviewing each one.

---

## What it does and does not do

| Capability | Status |
|---|---|
| Find capital-yield offers (bonuses, HYSA/FD, staking) | **Yes**, from human-recorded real observations (`MANUAL_ENTRY`), or an operator-configured live rate endpoint |
| Find gig work | **Yes**, from human-recorded real postings. Upwork adapter uses their official API and needs an approved token. **No Fiverr adapter exists** |
| Scrape Upwork / Fiverr | **No.** Both prohibit it — see [docs/PLATFORM_TOS.md](docs/PLATFORM_TOS.md) |
| Arbitrage | **No data source implemented.** Disabled, and gated behind >$50 measured capital |
| Classify legality | **First-pass only**, from human-authored rules that must cite ingested primary sources. Fail-closed |
| Compute tax | **First-pass estimate only.** One flat rate per jurisdiction from config. Not a filing |
| Move money | **No.** Every real-world step is performed by a named human who reports the actual outcome |
| Revoke API keys | Local key material: **yes, really destroyed**. Provider-side: **human checklist** |
| Close positions / withdraw funds | Computes exactly what is open and issues per-person instructions; the ledger only records it once a human confirms a transaction reference |

Anything that would require inventing a number is left undone and reported as a
warning instead.

---

## Non-negotiable design rules

These are enforced by code and asserted by [tests/test_design_rules.py](tests/test_design_rules.py):

1. **Real data only.** No `simulate()`, no `random`, no sample offers. A scanner
   with no working source returns nothing and says why.
2. **The legal gate runs before execution, always** — and again immediately
   before execution, not trusted from scan time. `AMBIGUOUS`, `CONDITIONAL` and
   `UNREVIEWED` all require a recorded human approval. `PROHIBITED` can never be
   approved. There is no auto-approval switch anywhere in the codebase.
3. **Capital and time are separate, non-fungible resources.** The solver has one
   dollar budget and per-person hour budgets that never appear in the same
   constraint. There is no hours↔dollars conversion function in the codebase.
4. **Every action names a person.** `person` is `NOT NULL` on every strategy,
   execution, ledger row and tax event.
5. **Staged execution only.** `DRY_RUN → STAGED → BOUNDED → FULL`. Stages are
   earned by real settled executions. The $3 first-deployment ceiling is a module
   constant; config can only tighten it.
6. **The kill switch is real and testable.** Sandbox-verified end-to-end in
   [tests/test_killswitch.py](tests/test_killswitch.py).
7. **No legal or tax output is presented as final.** Every artefact carries a
   disclaimer and a `REVIEWED`/`UNREVIEWED — DO NOT FILE` stamp.

---

## The console

A React + TypeScript SPA at **`/ui`**, built by Vite and served by FastAPI.

| | |
|---|---|
| dev | http://localhost:8001/ui/ |
| prod | http://localhost:8000/ui/ |

It shows capital and hours, kill-switch conditions, autonomy stage and track
record, pending approvals, scanner output, legal-gate health, the tax estimate and
recent cycles. You can **record a real observed offer**, **approve or reject** a
pending decision (with the outcome you actually observed), run a **dry-run cycle**,
and **fire the kill switch**.

It cannot execute live. There is no HTTP route to live execution, the API client
has no method for it, and two tests enforce that — one against the OpenAPI schema,
one against the built JS bundle.

```bash
# hot-reload against a running stack (proxies to :8001 by default)
npm --prefix ui install
npm --prefix ui run dev            # http://localhost:5173
VITE_API_TARGET=http://localhost:8000 npm --prefix ui run dev   # against prod

# production build — Docker does this itself in a node stage
npm --prefix ui run build          # -> app/static/, gitignored
```

## Two deployments

`AGENT_ENVIRONMENT` is `dev` or `prod`, and **defaults to `prod`** when unset —
the fail-safe direction. Full detail in [docs/ENVIRONMENTS.md](docs/ENVIRONMENTS.md).

| | dev | prod |
|---|---|---|
| Purpose | exercise the machinery | actually operate |
| Identity values | fake, format-valid, from `.env.dev` | real, from SSM Parameter Store |
| Config | `config/agent.dev.yaml` | `config/agent.yaml` |
| Database | `income_agent_dev`, own volume | `income_agent` |
| Ports | 8001 / 5433 / 6380 | 8000 / 5432 / 6379 |
| Tax report stamp | `DEV — SYNTHETIC DATA` | `UNREVIEWED` → `REVIEWED` |
| Live-run phrase | `DEV RUN, NO REAL MONEY` | `I UNDERSTAND THIS MOVES REAL MONEY` |
| Hard caps ($3 / $100 / $10) | identical — module constants | identical |

In dev you *will* run `--live`. No money moves, but ledger rows and tax events get
written from figures you type in. The `deployment` table records which environment
claimed each database, and a process from the other environment is refused before
it reads or writes a row — so dev figures can never reach a prod ledger.

```bash
# dev, alongside a running prod stack
cp .env.dev.example .env.dev            # fake PANs already filled in
docker compose -f docker-compose.yml -f docker-compose.dev.yml \
               --env-file .env.dev -p income-agent-dev up -d
curl localhost:8001/health
```

## Setup

### With Docker (recommended)

```bash
cp .env.example .env
python -m app.crypto --generate-key      # paste into AGENT_SECRET_KEY in .env
# fill in PAN_A / BANK_A / PAN_B / BANK_B in .env

docker compose up -d
curl localhost:8000/health
```

Services: `postgres`, `redis`, `migrate` (runs `alembic upgrade head` once),
`api` on :8000, and `killswitch` as a **separate process** so a wedged API cannot
take the safety net down with it.

### Locally

```bash
python -m venv venv && venv\Scripts\activate        # Windows
pip install -r requirements.txt

# postgres + redis only
docker compose up -d postgres redis

set DATABASE_URL=postgresql+psycopg2://agent:agent@localhost:5432/income_agent
alembic upgrade head
uvicorn app.main:app --reload
```

Tests run on SQLite and need no services:

```bash
pytest                     # 200+ tests, ~30s
```

### `/health`

Never raises. It reports `ok`, `degraded` (missing secrets or unreachable DB) or
`halted` (kill switch fired), with a per-component breakdown.

---

## First run, in order

```bash
# 1. See what the agent thinks it can do. Nothing has been funded yet.
python -m app.cli status

# 2. Seed the ledger with the capital you actually deposited. Explicit, once.
python -m app.cli bootstrap-capital --funded-by "both of us, 17 Aug"

# 3. Record a real offer you have personally seen (see the schema in
#    data/manual_offers.yaml). Or use the admin endpoint, which validates first.
curl -X POST localhost:8000/admin/manual-offers/capital_yield \
     -H 'content-type: application/json' -d @offer.json

# 4. Dry-run cycle: scan -> legal gate -> solve -> simulate nothing.
python -m app.cli cycle

# 5. The gate will have opened a legal-review approval. Read the primary source,
#    ingest it, then decide.
python -m app.cli legal ingest-file rbi_circular.txt \
       --jurisdiction IN --citation "RBI Master Direction X, para 4" \
       --source-url "https://rbi.org.in/..." --supplied-by "K"
python -m app.cli approvals list
python -m app.cli approvals decide <id> --approve --by "K" --note "why"

# 6. Dry run again — now it plans. Read the plan. Then, only when ready:
python -m app.cli cycle --live --stage STAGED
```

Step 6 requires an interactive terminal, types out what it is about to do,
demands the exact phrase `I UNDERSTAND THIS MOVES REAL MONEY`, and *still*
blocks on a recorded per-execution approval.

Live execution exists **only in the CLI**. No HTTP endpoint can execute live —
asserted by a test against the OpenAPI schema.

---

## Where each phase lives

| Phase | Code | Tests |
|---|---|---|
| 0 — infrastructure | [app/main.py](app/main.py), [app/db.py](app/db.py), [alembic/](alembic/), [docker-compose.yml](docker-compose.yml) | [tests/test_api.py](tests/test_api.py) |
| 0.1 — identity & legal foundation | [app/models/identity.py](app/models/identity.py), [app/config.py](app/config.py), [app/crypto.py](app/crypto.py), [app/legal/](app/legal/) | [test_config_identity.py](tests/test_config_identity.py), [test_legal_gate.py](tests/test_legal_gate.py) |
| 1 — capital yield scanner | [app/scanners/capital_yield.py](app/scanners/capital_yield.py) | [tests/test_scanners.py](tests/test_scanners.py) |
| 2 — time labour scanner | [app/scanners/time_labor.py](app/scanners/time_labor.py), [docs/PLATFORM_TOS.md](docs/PLATFORM_TOS.md) | [tests/test_scanners.py](tests/test_scanners.py) |
| 3 — constraint solver | [app/solver/allocator.py](app/solver/allocator.py) | [tests/test_solver.py](tests/test_solver.py) |
| 4 — execution engine | [app/execution/](app/execution/) | [tests/test_execution.py](tests/test_execution.py) |
| 5 — kill switch | [app/killswitch/](app/killswitch/) | [tests/test_killswitch.py](tests/test_killswitch.py) |
| 6 — orchestrator | [app/orchestrator.py](app/orchestrator.py) | [tests/test_orchestrator.py](tests/test_orchestrator.py) |

Supporting: [app/ledger.py](app/ledger.py) (append-only capital & time ledgers),
[app/tax/estimator.py](app/tax/estimator.py), [app/secrets_store.py](app/secrets_store.py),
[app/cli.py](app/cli.py).

---

## The kill switch

Triggers, any one of which is sufficient:

| Trigger | Condition |
|---|---|
| `HARD_DEADLINE` | `now >= agent.hard_deadline` |
| `CAPITAL_FLOOR_BREACH` | total holdings ≤ `minimum_capital_floor_usd`, **once funded** |
| `NO_VIABLE_STRATEGY` | `no_viable_strategy_weeks` consecutive cycles with no feasible plan |
| `MANUAL` | a human fired it |

On firing it records the halt **first** (so nothing new can start mid-teardown),
then: revoke API keys → close positions → withdraw funds → generate tax report →
alert the humans. Every action reports its honest mode:

- `AUTOMATED` — done, in full, by itself
- `PARTIAL` — the automatable half is done; a human checklist remains
- `HUMAN_REQUIRED` — nothing was possible without a person; instructions issued
- `FAILED` — attempted, did not work

A failing action never aborts the rest of the teardown. Resuming requires
`python -m app.cli killswitch clear-halt --by NAME --note "why"` — logged, and
not a config toggle.

```bash
python -m app.cli killswitch check           # conditions, no side effects
python -m app.cli killswitch watch           # the daemon (also its own container)
python -m app.cli killswitch fire --by K --reason "..."
```

---

## Secrets

- Identity secrets resolve through a chain: `ENV:PAN_A|SSM:/income-agent/prod/person_a/pan`.
  Dev sets the env var; prod leaves it empty and the chain falls through to AWS
  Parameter Store. One config file, no duplication. If every source fails the
  field is left **unset** and execution is blocked — never a placeholder.
  `/config` reports which source won for each reference, and never the value.
- Only the last 4 characters of any secret ever appear in a log, API response, or
  report artefact.
- Provider API keys live in `data/secrets.json` as Fernet ciphertext. The key
  comes from `AGENT_SECRET_KEY`, or from the SSM parameter named in
  `AGENT_SECRET_KEY_SSM_PARAM` so prod never puts it in an env file. Every stored
  key needs a `revocation_url` so the kill switch can tell a human where to go.
- `.env`, `.env.dev`, `data/secrets.json` and `data_dev/` are gitignored.

---

## Before any real money moves

Work through [docs/VERIFICATION.md](docs/VERIFICATION.md). It maps each item on
the checklist to the test or command that demonstrates it, and lists the two
items no amount of code can discharge for you: a lawyer reviewing the legal
rules, and a CA reviewing the tax assumptions.

## Not a lawyer, not an accountant

This codebase performs no legal or tax reasoning. It stores text a human read,
applies rules a human wrote, and multiplies by a rate a human typed in. Treat
every such output as a first draft for a professional to correct.
