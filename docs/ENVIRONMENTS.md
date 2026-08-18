# Dev and prod

Two deployments, two databases, two sets of rules. The point of the dev one is to
watch the machinery work — approval gates, ledger writes, settlement maths, tax
events, the kill switch — without real money and without real identity data.

## The one thing to understand about dev

In dev you will run `--live`. That does not move money — nothing in this system
can — but it *does* write ledger rows, tax events and realised P&L from numbers
**you type in**. Those numbers are invented. That is the only way to exercise the
settlement path, and it is fine, as long as those rows can never be mistaken for
real ones.

Three mechanisms make that true:

1. **`AGENT_ENVIRONMENT`** is `dev` or `prod`, and defaults to `prod` when unset —
   the fail-safe direction.
2. **The database is claimed.** The first process to touch a database writes a row
   to the `deployment` table naming its environment. A process running under the
   other environment is then refused before it reads or writes anything. There is
   no override flag; point `DATABASE_URL` somewhere else instead.
3. **Dev artefacts are stamped.** A dev tax report reads
   `DEV — SYNTHETIC DATA, NOT A TAX RECORD`, and `tax.reviewed_by_professional:
   true` cannot override that. `/health` and `/status` both state the environment.

The live-run confirmation phrase also differs, so muscle memory from a dev run
doesn't carry you through the production prompt:

| Environment | Phrase you must type |
|---|---|
| dev | `DEV RUN, NO REAL MONEY` |
| prod | `I UNDERSTAND THIS MOVES REAL MONEY` |

## Running the dev stack

```bash
cp .env.dev.example .env.dev
python -m app.crypto --generate-key        # a THROWAWAY key, not the prod one
# paste it into AGENT_SECRET_KEY in .env.dev

docker compose -f docker-compose.yml -f docker-compose.dev.yml \
               --env-file .env.dev up -d

curl localhost:8001/health                 # note the port: dev is 8001
```

The dev override gives you a separate database (`income_agent_dev`), a separate
volume, a separate `data_dev/` directory, and different host ports — so a dev and
a prod stack can run side by side without touching each other.

`config/agent.dev.yaml` differs from prod only in knobs that make the guards
observable in minutes:

| Setting | prod | dev | why |
|---|---|---|---|
| `no_viable_strategy_weeks` | 4 | **1** | watch the kill switch fire after one empty cycle |
| `minimum_capital_floor_usd` | 5 | **1** | room to record a loss without instantly halting |
| `mandatory_approval_weeks` | 4 | **0** | lets you test the approval-relax path deliberately |

The **hard** caps are identical, because they are module constants in
[app/execution/staging.py](../app/execution/staging.py), not config: $3 first
deployment, $100 position, $10 daily loss, and the stage ordering. No config file
in any environment can move them.

Dev identity values are fake but format-valid (`AAAPZ1234C`), so the PAN validator
exercises properly. `config/agent.dev.yaml` deliberately has **no SSM fallback** —
a dev process must never be able to read a production parameter, and a test
asserts that.

## Things worth doing in dev

```bash
DEV="docker compose -f docker-compose.yml -f docker-compose.dev.yml --env-file .env.dev"

$DEV exec api python -m app.cli env                     # confirm dev owns the DB
$DEV exec api python -m app.cli bootstrap-capital --funded-by "dev drill"

# Watch the kill switch trigger on an empty cycle (dev sets the limit to 1 week)
$DEV exec api python -m app.cli cycle
$DEV exec api python -m app.cli killswitch check
$DEV exec api python -m app.cli killswitch clear-halt --by you --note "drill over"

# Exercise the full live path with invented numbers
$DEV exec api python -m app.cli cycle --live --stage STAGED
$DEV exec api python -m app.cli approvals decide <id> --approve --by you \
       --result amount_usd=4.5 --result external_ref=DEV-TXN-1
$DEV exec api python -m app.cli tax report              # stamped DEV

# Prove the cross-environment guard actually bites
$DEV exec -e AGENT_ENVIRONMENT=prod api python -m app.cli env   # expect a refusal
```

That last one is worth running once. It should fail with
`this database was claimed by the 'dev' deployment`.

## Moving to prod: secrets via SSM

`config/agent.yaml` resolves each secret through a chain, left to right:

```yaml
pan: "ENV:PAN_A|SSM:/income-agent/prod/person_a/pan"
```

So prod needs **no** identity values in `.env` at all — leave those lines empty
and the chain falls through to Parameter Store. `/health` reports which source
won for each reference, and never the value.

### Parameters to create

All as `SecureString`, so they are KMS-encrypted at rest:

| Parameter | Contents |
|---|---|
| `/income-agent/prod/person_a/pan` | person_a's PAN |
| `/income-agent/prod/person_a/bank` | person_a's bank account reference |
| `/income-agent/prod/person_b/pan` | person_b's PAN |
| `/income-agent/prod/person_b/bank` | person_b's bank account reference |
| `/income-agent/prod/fernet_key` | output of `python -m app.crypto --generate-key` |

```bash
aws ssm put-parameter --name /income-agent/prod/person_a/pan \
  --type SecureString --key-id alias/income-agent --value "<PAN>"
```

**Careful:** passing a secret as `--value` puts it in your shell history and
process list. Either create these in the AWS console, or disable history first
(`set +o history` in bash), or pipe from a password manager. Do not put them in a
file and use `file://` — that writes the plaintext to disk.

### Environment for the prod task

```
AGENT_ENVIRONMENT=prod
AGENT_CONFIG=config/agent.yaml
AWS_REGION=ap-south-1
AGENT_SECRET_KEY_SSM_PARAM=/income-agent/prod/fernet_key
DATABASE_URL=postgresql+psycopg2://...
# PAN_A / BANK_A / PAN_B / BANK_B intentionally absent
```

`AGENT_SECRET_KEY` is read from the env var if set, otherwise from the parameter
named in `AGENT_SECRET_KEY_SSM_PARAM`. Prefer the second in prod so the key never
appears in a task definition or an env file.

### IAM policy for the task role

Least privilege — read only, scoped to this prefix, plus decrypt on the one key:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadAgentParameters",
      "Effect": "Allow",
      "Action": ["ssm:GetParameter", "ssm:GetParameters"],
      "Resource": "arn:aws:ssm:ap-south-1:<ACCOUNT_ID>:parameter/income-agent/prod/*"
    },
    {
      "Sid": "DecryptAgentParameters",
      "Effect": "Allow",
      "Action": ["kms:Decrypt"],
      "Resource": "arn:aws:kms:ap-south-1:<ACCOUNT_ID>:key/<KEY_ID>",
      "Condition": {
        "StringEquals": {"kms:ViaService": "ssm.ap-south-1.amazonaws.com"}
      }
    }
  ]
}
```

Note what is **not** granted: no `ssm:PutParameter`, no `ssm:DeleteParameter`, no
wildcard on parameter paths, and no `kms:Encrypt`. The agent reads its secrets and
can do nothing else with them. Rotating a value is a human action from a different
credential.

Credentials should come from the task/instance role. Do not put AWS access keys in
`.env`.

### Verifying prod picked up SSM

```bash
curl localhost:8000/health | jq '.deployment, .components.config'
```

Expect `environment: "prod"`, `ready_for_execution: true`, `missing_secrets: []`,
and every entry in `secret_sources` showing `"source": "SSM:/income-agent/prod/..."`.
If a reference failed, the response lists exactly which sources were tried and how
each one failed — `ParameterNotFound`, `AccessDeniedException`, no region, boto3
missing — without ever printing a value.

## Promoting nothing

There is deliberately no dev→prod data migration. The prod ledger starts empty and
is seeded by `bootstrap-capital` with money you actually deposited. Dev rows stay
in the dev database forever; the point of the drill was the muscle memory, not the
data.

Before the first prod cycle, work through [VERIFICATION.md](VERIFICATION.md)
against the **prod** stack. A green dev run proves the code paths work; it proves
nothing about your legal rules, your tax rates, or your real offers.
