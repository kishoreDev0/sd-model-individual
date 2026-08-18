import type { Health } from '../types'
import { Badge, type Tone } from './primitives'

const STATUS_TONE: Record<string, Tone> = { ok: 'ok', degraded: 'warn', halted: 'bad' }

export function Header(
  { health, updatedAt, loading, error, onRefresh }:
  {
    health: Health | null
    updatedAt: Date | null
    loading: boolean
    error: string | null
    onRefresh: () => void
  },
) {
  const env = health?.deployment?.environment
  return (
    <header className="bar">
      <h1>Income Agent</h1>
      {env && <Badge tone={env === 'dev' ? 'warn' : 'ok'}>{env}</Badge>}
      {health && <Badge tone={STATUS_TONE[health.status] ?? 'warn'}>{health.status}</Badge>}
      {health?.components?.kill_switch?.halted && <Badge tone="bad">halted</Badge>}
      <div className="spacer" />
      {error
        ? <span className="err">{error}</span>
        : <span className="muted mono">{updatedAt ? updatedAt.toLocaleTimeString() : '…'}</span>}
      <button onClick={onRefresh} disabled={loading}>
        {loading ? 'Refreshing…' : 'Refresh'}
      </button>
    </header>
  )
}

export function Banners({ health }: { health: Health | null }) {
  if (!health) return null
  const banners: { tone: 'warn' | 'bad'; text: string }[] = []

  const killSwitch = health.components?.kill_switch
  if (killSwitch?.halted) {
    banners.push({
      tone: 'bad',
      text: `HALTED — ${killSwitch.reason ?? 'the kill switch fired'}. Nothing executes `
        + 'until a human clears the halt from the CLI.',
    })
  }
  if (health.deployment?.data_is_synthetic) {
    banners.push({ tone: 'warn', text: health.deployment.warning ?? 'DEV deployment — synthetic data.' })
  }
  if (health.deployment?.mismatch) {
    banners.push({
      tone: 'bad',
      text: `This database belongs to the ${health.deployment.database_claimed_by} deployment `
        + `but the API is running as ${health.deployment.environment}.`,
    })
  }
  const config = health.components?.config
  if (config && config.ready_for_execution === false) {
    banners.push({
      tone: 'warn',
      text: 'Not ready for execution. Unresolved secret references: '
        + (config.missing_secrets ?? []).join(', '),
    })
  }

  return (
    <>
      {banners.map((b) => (
        <div className={`banner ${b.tone}`} key={b.text}>{b.text}</div>
      ))}
    </>
  )
}
