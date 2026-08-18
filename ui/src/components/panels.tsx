import type { CycleRow, Status, TaxReport } from '../types'
import { Badge, Card, Empty, KeyValues, Note, Stat, money } from './primitives'

export function CapitalCard({ status }: { status: Status | null }) {
  const c = status?.capital
  return (
    <Card title="Capital">
      <div className="stats">
        <Stat label="Deployable" value={money(c?.deployable_usd)} />
        <Stat label="Deployed" value={money(c?.deployed_usd)} />
      </div>
      <div className="stats" style={{ marginTop: 14 }}>
        <Stat label="Tax reserve" value={money(c?.tax_reserve_usd)} />
        <Stat label="Total held" value={money(c?.total_holdings_usd)} />
      </div>
      <Note>
        Balances are derived by summing append-only ledger rows, never stored and
        mutated. The tax reserve is ring-fenced — the solver never plans against it.
      </Note>
    </Card>
  )
}

export function TimeCard({ status }: { status: Status | null }) {
  const hours = Object.entries(status?.hours_available ?? {})
  return (
    <Card title="Time this week">
      {hours.length
        ? <KeyValues rows={hours.map(([person, h]) => [person, `${h} h`])} />
        : <Empty>No people configured.</Empty>}
      <Note>
        Hours and capital are separate, non-fungible pools. There is no
        hours-to-money conversion anywhere in the system, and a test enforces that.
      </Note>
    </Card>
  )
}

export function KillSwitchCard(
  { status, onFire }: { status: Status | null; onFire: () => void },
) {
  const k = status?.kill_switch
  const days = k ? (k.seconds_to_deadline / 86400).toFixed(1) : '—'
  return (
    <Card
      title="Kill switch"
      badge={k?.trigger ? <Badge tone="bad">{k.trigger}</Badge> : undefined}
    >
      <KeyValues rows={[
        ['Deadline', k ? `${k.deadline.slice(0, 10)} (${days} d)` : '—'],
        ['Holdings vs floor', k ? `${money(k.total_holdings_usd)} / ${money(k.capital_floor_usd)}` : '—'],
        ['Ever funded', String(k?.ever_funded ?? '—')],
        ['Infeasible weeks', k ? `${k.consecutive_infeasible_weeks} / ${k.infeasible_week_limit}` : '—'],
        ['Already halted', String(k?.already_halted ?? '—')],
      ]} />
      <div className="actions" style={{ marginTop: 12 }}>
        <button className="danger" onClick={onFire}>Fire kill switch…</button>
      </div>
      <Note>
        Fires on hard deadline, capital-floor breach, or N consecutive cycles with
        no feasible plan. An unfunded agent holding $0 is not a floor breach.
      </Note>
    </Card>
  )
}

export function AutonomyCard({ status }: { status: Status | null }) {
  const t = status?.track_record
  return (
    <Card title="Autonomy">
      <KeyValues rows={[
        ['Highest permitted stage', <strong key="s">{status?.highest_permitted_stage ?? '—'}</strong>],
        ['Weeks completed', String(status?.weeks_completed ?? '—')],
        ['Dry runs', String(t?.dry_runs ?? '—')],
        ['Staged successes', String(t?.staged_successes ?? '—')],
        ['Bounded successes', String(t?.bounded_successes ?? '—')],
        ['Failures', String(t?.failures ?? '—')],
        ['Approval forced', String(status?.approval_forced ?? '—')],
      ]} />
      <Note>{status?.approval_note}</Note>
    </Card>
  )
}

export function LegalCard({ status }: { status: Status | null }) {
  const l = status?.legal_gate
  return (
    <Card title="Legal gate">
      <KeyValues rows={[
        ['Rules loaded', String(l?.rules_loaded ?? '—')],
        ['Corpus attached', String(l?.corpus_attached ?? '—')],
        ['Corpus coverage', JSON.stringify(l?.corpus_coverage ?? {})],
        ['Fail closed', String(l?.fail_closed ?? '—')],
      ]} />
      {!!l?.problems?.length && (
        <ul className="plain">
          {l.problems.map((p) => <li key={p}>{p}</li>)}
        </ul>
      )}
      <Note>
        With no human-authored rules every strategy resolves to UNREVIEWED, which
        blocks exactly as hard as AMBIGUOUS. That is the correct starting state.
      </Note>
    </Card>
  )
}

export function TaxCard({ tax }: { tax: TaxReport | null }) {
  const provisional = !!tax && (tax.STATUS.includes('DO NOT FILE') || tax.STATUS.startsWith('DEV'))
  return (
    <Card
      title="Tax estimate"
      badge={tax ? <Badge tone={provisional ? 'warn' : 'ok'}>{provisional ? 'provisional' : 'reviewed'}</Badge> : undefined}
    >
      <KeyValues rows={[
        ['Status', tax?.STATUS ?? '—'],
        ['Estimated liability', money(tax?.totals.estimated_tax_usd)],
        ['Reserve held', money(tax?.totals.tax_reserve_held_usd)],
        ['Reserve sufficient', String(tax?.totals.reserve_is_sufficient ?? '—')],
        ['Events', String(tax?.events.length ?? 0)],
      ]} />
      <Note>{tax?.DISCLAIMER}</Note>
    </Card>
  )
}

export function CyclesCard({ cycles }: { cycles: CycleRow[] }) {
  return (
    <Card title="Recent cycles" wide>
      {cycles.length ? (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Week</th><th>Found</th><th>Cleared</th>
                <th>Feasible</th><th>Executions</th><th>Notes</th>
              </tr>
            </thead>
            <tbody>
              {cycles.map((c) => (
                <tr key={c.week_start}>
                  <td className="mono">{c.week_start.slice(0, 10)}</td>
                  <td>{c.strategies_found}</td>
                  <td>{c.strategies_cleared}</td>
                  <td>
                    <Badge tone={c.plan_feasible ? 'ok' : 'neutral'}>
                      {c.plan_feasible ? 'yes' : 'no'}
                    </Badge>
                  </td>
                  <td>{c.executions_started}</td>
                  <td className="muted">{c.notes}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <Empty>No cycles run yet.</Empty>}
      <Note>
        Consecutive infeasible weeks here are what drive the NO_VIABLE_STRATEGY
        kill-switch trigger.
      </Note>
    </Card>
  )
}
