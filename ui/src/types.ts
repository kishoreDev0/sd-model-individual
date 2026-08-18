// Shapes returned by the FastAPI console endpoints.
// Money and hours arrive as strings — they are Decimal server-side and must not
// be parsed into floats for anything but display.

export interface Deployment {
  environment: 'dev' | 'prod'
  is_production: boolean
  data_is_synthetic: boolean
  database_claimed_by?: string | null
  mismatch?: boolean
  warning?: string
}

export interface Health {
  status: 'ok' | 'degraded' | 'halted'
  version: string
  checked_at: string
  deployment?: Deployment
  components: {
    config?: { ok: boolean; ready_for_execution?: boolean; missing_secrets?: string[]; error?: string }
    database?: { ok: boolean; error?: string }
    kill_switch?: { ok: boolean; halted?: boolean; reason?: string | null; error?: string }
  }
}

export interface KillSwitchConditions {
  now: string
  deadline: string
  seconds_to_deadline: number
  deadline_breached: boolean
  total_holdings_usd: string
  capital_floor_usd: string
  ever_funded: boolean
  floor_breached: boolean
  consecutive_infeasible_weeks: number
  infeasible_week_limit: number
  no_viable_strategy: boolean
  already_halted: boolean
  trigger: string | null
}

export interface PendingApproval {
  id: string
  kind: string
  subject: string
  person: string
  summary: string
}

export interface Status {
  deployment: Deployment
  weeks_completed: number
  approval_forced: boolean
  approval_note: string
  highest_permitted_stage: string
  track_record: {
    dry_runs: number
    staged_successes: number
    bounded_successes: number
    failures: number
  }
  capital: {
    deployable_usd: string
    deployed_usd: string
    tax_reserve_usd: string
    total_holdings_usd: string
    loss_today_usd: string
  }
  hours_available: Record<string, string>
  kill_switch: KillSwitchConditions
  pending_approvals: PendingApproval[]
  legal_gate: {
    rules_loaded: number
    problems: string[]
    corpus_attached: boolean
    corpus_coverage: Record<string, number>
    fail_closed: boolean
    disclaimer: string
  }
}

export interface ScanResultRow {
  scanner: string
  ran: boolean
  disabled_reason: string | null
  found: number
  sources_used: string[]
  warnings: string[]
  rejected: { id?: string; strategy_key?: string; reason: string }[]
}

export interface ScannedStrategy {
  strategy_key: string
  title: string
  person: string
  resource_kind: string
  capital_required_usd: string
  time_required_hrs: string
  expected_return_usd: string
  confidence: number
  source: string
  observed_by: string
}

export interface Scan {
  deployable_capital_usd: string
  results: ScanResultRow[]
  strategies: ScannedStrategy[]
}

export interface TaxReport {
  STATUS: string
  DISCLAIMER: string
  reviewed_by_professional: boolean
  totals: {
    estimated_tax_usd: string
    tax_reserve_held_usd: string
    reserve_shortfall_usd: string
    reserve_is_sufficient: boolean
  }
  events: unknown[]
}

export interface CycleRow {
  week_start: string
  strategies_found: number
  strategies_cleared: number
  plan_feasible: boolean
  executions_started: number
  notes: string | null
}

export interface CycleReport {
  halted: boolean
  stage: string
  approval_forced: boolean
  plan: { feasible: boolean; reason: string; solver_status: string } | null
  notes: string[]
}

export interface FireReport {
  trigger: string
  ok: boolean
  outstanding_human_steps: string[]
  actions: { name: string; mode: string; ok: boolean; detail: string }[]
}
