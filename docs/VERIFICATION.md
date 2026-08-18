# Verification checklist — run before any real money moves

Each item names the evidence. Items marked **HUMAN ONLY** cannot be discharged by
code, and no test in this repo pretends otherwise.

---

## 1. Kill switch tested end-to-end in sandbox — keys, positions, funds, tax report all verified

```bash
pytest tests/test_killswitch.py -v
```

What the suite actually proves:

| Assertion | Test |
|---|---|
| Each trigger fires under a fake clock / fake ledger state | `test_fake_deadline_triggers`, `test_fake_capital_floor_breach_triggers`, `test_no_viable_strategy_for_n_weeks_triggers` |
| A feasible week resets the no-viable-strategy counter | `test_a_feasible_week_resets_the_counter` |
| Money in an open position does not trip the floor | `test_deployed_capital_counts_towards_the_floor` |
| All five actions are invoked, in order, with the trigger and snapshot | `test_every_action_is_invoked_in_order` |
| API key ciphertext is genuinely destroyed and the key stops working | `test_revoke_api_keys_really_destroys_local_material` |
| The provider-side revocation URL reaches the human checklist | same test |
| Open positions are enumerated from the ledger with per-person instructions | `test_close_positions_reports_exactly_what_is_open` |
| Withdrawal instructions cover both cash and the tax reserve, per person | `test_withdraw_funds_lists_every_person_and_the_reserve` |
| Confirmed close/withdrawal actually move the ledger buckets | `test_confirmed_close_and_withdrawal_move_the_ledger` |
| The tax report file is written and stamped `UNREVIEWED — DO NOT FILE` | `test_tax_report_is_written_and_stamped_unreviewed` |
| An alert artefact is written even with no webhook configured | `test_alert_is_written_even_without_a_webhook` |
| The halt is in force *while* actions are still running | `test_halt_is_recorded_before_actions_run` |
| One failing action does not abort the teardown | `test_a_failing_action_does_not_abort_the_teardown` |
| A fired kill switch blocks all execution | `test_a_fired_kill_switch_blocks_all_execution` (test_execution.py) |
| The full default teardown runs every step for real against temp dirs | `test_full_default_teardown_runs_every_step_for_real` |

Then do it once by hand, against a throwaway database:

```bash
set DATABASE_URL=sqlite:///killswitch_drill.db
set AGENT_SECRETS_PATH=drill_secrets.json
alembic upgrade head
python -m app.cli bootstrap-capital --funded-by "drill"
python -m app.cli secrets put drill_key --provider Example \
       --revocation-url https://example.test/keys --value not-a-real-key
python -m app.cli killswitch fire --by "you" --reason "drill"
python -m app.cli secrets list        # expect active: false
dir data\killswitch                   # expect a tax report and an ALERT file
python -m app.cli killswitch check    # expect halted: true
python -m app.cli cycle               # expect halted: true, nothing runs
```

Read the `outstanding_human_steps` list from the fire report and confirm each item
is something you could actually do at 3am. If any instruction is vague, fix it
before you trust the switch.

- [ ] Automated suite green
- [ ] Manual drill completed, artefacts inspected
- [ ] Every checklist item is actionable as written

---

## 2. Every scanner's data source confirmed real (not fabricated/simulated)

```bash
pytest tests/test_design_rules.py -v
python -m app.cli scan
```

- `test_no_simulation_functions_exist_in_app_code` — no `simulate`/`fake_`/`mock_`
  producer functions anywhere in `app/`
- `test_source_type_has_no_simulated_member` — the provenance enum has exactly
  `MANUAL_ENTRY`, `LIVE_API`, `PUBLIC_FEED`
- `test_app_code_does_not_use_randomness_for_numbers` — `random` is not imported
- `test_scanners_ship_with_no_example_offers` — the manual store ships empty
- `test_arbitrage_ships_disabled` — and it has no data source at all

`app.cli scan` prints, per scanner, whether it ran, which sources it used, and
every warning. Confirm each `sources_used` entry corresponds to something you can
point at. For each strategy the scan reports, check `observed_by` names a real
person and `source` is a URL you can open.

ToS position for the gig platforms is documented and dated in
[PLATFORM_TOS.md](PLATFORM_TOS.md). Re-check it before enabling `UPWORK_API`.

- [ ] Design-rule tests green
- [ ] Every `sources_used` entry traced to a real endpoint or a real observation
- [ ] Platform ToS re-checked on today's date

---

## 3. Legal gate manually reviewed for the first 10+ strategies it clears

The gate cannot clear anything until you write rules, and a rule is refused
unless its citations resolve to text you ingested:

```bash
pytest tests/test_legal_gate.py -v
curl localhost:8000/legal/sources        # the primary sources to read
curl localhost:8000/legal/health         # rules_loaded, problems, corpus coverage
```

For each of the first ten strategies the gate marks `CLEAR`:

1. Open the cited corpus document and read the passage yourself.
2. Confirm the rule's `match` block cannot accidentally catch a different
   strategy class (`strategy_key_pattern` is a regex — check it).
3. Confirm `reviewed_by` names the lawyer who actually read it.
4. Record the review in your own notes with the date and the strategy key.

Watch for the downgrades the gate applies and make sure you understand each:
`CLEAR` without `reviewed_by` → `AMBIGUOUS`; `CONDITIONAL` with no conditions →
`AMBIGUOUS`; any citation not in the corpus → `AMBIGUOUS`; strictest matching rule
wins.

- [ ] `legal/health` shows zero `problems`
- [ ] 10+ cleared strategies individually read against their cited source
- [ ] **HUMAN ONLY** — a qualified lawyer has reviewed the rule set

---

## 4. Solver output manually sanity-checked against the actual $10 + 20 hrs constraints

```bash
pytest tests/test_solver.py -v
python -m app.cli cycle          # read the `plan` block
```

With $10 seeded and 30% reserved, deployable capital is **$7.00** and hours are
**10 + 10**. On the printed plan, check by hand:

- `total_capital_usd` ≤ 7.00 and ≤ the stage cap (3.00 at `STAGED`)
- `hours_by_person` never exceeds 10 for either person
- `total_hours` ≤ 20
- No allocation both spends capital and consumes hours (they are separate
  strategies by construction — `test_time_strategy_cannot_declare_capital`)
- `expected_return_usd` equals the sum of the per-allocation figures, and each
  matches the `return_basis` string on the underlying offer
- `reason` lists every skipped strategy and why

Deliberately try to break it: add an offer needing $50, one needing 30 hours, and
one with a negative return. All three must be skipped with an explicit reason.

- [ ] Solver tests green
- [ ] One plan recomputed by hand and it matched
- [ ] Over-budget / over-hours / negative-return offers all rejected with reasons

---

## 5. First live execution capped at ≤ $3, human-approved, single strategy only

```bash
pytest tests/test_execution.py -v
```

- `test_config_cannot_raise_the_first_deployment_ceiling` — editing
  `max_first_deployment_usd` to 500 still yields a $3 cap
- `test_first_live_deployment_over_the_cap_is_refused`
- `test_staged_stage_allows_only_one_strategy`
- `test_stages_cannot_be_skipped` — `BOUNDED` is unreachable without a track record
- `test_live_execution_blocks_until_a_human_approves` — asserts the gate really
  polled and waited rather than returning immediately
- `test_rejected_approval_stops_execution_and_moves_no_money`
- `test_approval_timeout_is_treated_as_refusal`
- `test_a_failed_step_rolls_back_and_returns_the_capital`
- `test_dry_run_is_the_default_and_moves_nothing`

Before the first live run:

- [ ] `python -m app.cli status` shows `highest_permitted_stage: STAGED`
- [ ] The plan you are about to approve names exactly one strategy, ≤ $3
- [ ] You have read the approval's `provenance` and `return_basis` fields
- [ ] You have read the step list and can perform every step yourself
- [ ] You know which steps are irreversible (`reversible: false`) and accept that

---

## 6. A real accountant/CA has reviewed the `tax_rate_pct` assumptions and reporting logic

```bash
pytest tests/test_tax.py -v
curl localhost:8000/tax/report
```

The estimator applies **one flat rate per jurisdiction** from
`tax.default_rate_pct_by_jurisdiction`. It models none of: income heads, slabs,
surcharge, cess, deductions, presumptive taxation, DTAA relief, capital-gains
holding periods, or either person's other income.

Ask your CA specifically:

1. Is gig income business income or other income for each of us?
2. Does presumptive taxation apply, and does it change the rate?
3. What is each person's actual marginal rate, given their other income?
4. Do bank sign-up bonuses / staking yields have a different treatment?
5. Is any of this US-source income, and does that create a US filing obligation?
6. Is 30% withheld per receipt roughly right, or should it be higher?

Only after that: set `tax.reviewed_by_professional: true`. Until then every
report is stamped `UNREVIEWED — DO NOT FILE`.

- [ ] Report generated and sent
- [ ] **HUMAN ONLY** — CA has reviewed the rates and the methodology
- [ ] `reviewed_by_professional` flipped, with the CA's name recorded in your notes

---

## 7. Secrets (PAN, bank tokens, API keys) confirmed encrypted at rest, not in plaintext config

```bash
pytest tests/test_design_rules.py -k secret -v
pytest tests/test_config_identity.py -v
```

- `test_config_file_contains_no_secret_values` — every `pan:`/`bank:` line is an
  `ENV:` reference
- `test_no_secret_looking_literals_are_hardcoded` — no PAN-shaped literal in any
  source file
- `test_env_example_has_no_filled_in_values`
- `test_gitignore_excludes_the_secret_stores`
- `test_secrets_require_a_revocation_url`
- `test_secret_modules_refuse_to_work_without_a_key`
- `test_secrets_never_appear_in_repr_or_public_dict`
- `test_missing_env_leaves_field_unset_and_blocks_execution`

Then check by hand:

```bash
python -m app.cli secrets list                 # no values, only metadata
type data\secrets.json                         # ciphertext only
git status --short                             # .env and data/secrets.json absent
findstr /S /I "ABCDE" *.py *.yaml *.json       # your PAN must not appear anywhere
curl localhost:8000/config                     # pan_last4 only
curl localhost:8000/tax/report                 # pan_last4 only
```

- [ ] Secret-hygiene tests green
- [ ] `data/secrets.json` inspected — ciphertext only
- [ ] Nothing sensitive staged in git
- [ ] Your real PAN does not appear in any file in the repo

---

## Sign-off

| Item | Verified by | Date |
|---|---|---|
| 1. Kill switch drill | | |
| 2. Data sources real | | |
| 3. Legal gate reviewed (10+) | | |
| 3b. Lawyer sign-off | | |
| 4. Solver sanity check | | |
| 5. First live run ≤ $3 | | |
| 6. CA sign-off on tax | | |
| 7. Secrets at rest | | |

Do not start step 5 with any row above it blank.
