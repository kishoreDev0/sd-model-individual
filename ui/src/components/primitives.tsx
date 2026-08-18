import type { ReactNode } from 'react'

export type Tone = 'ok' | 'warn' | 'bad' | 'neutral'

export function Badge({ tone = 'neutral', children }: { tone?: Tone; children: ReactNode }) {
  return <span className={`badge ${tone}`}>{children}</span>
}

export function Card(
  { title, wide, badge, children }:
  { title: string; wide?: boolean; badge?: ReactNode; children: ReactNode },
) {
  return (
    <section className={wide ? 'card wide' : 'card'}>
      <h2>{title}{badge}</h2>
      {children}
    </section>
  )
}

export function KeyValues({ rows }: { rows: [string, ReactNode][] }) {
  return (
    <dl>
      {rows.map(([key, value]) => (
        <div className="kv" key={key}>
          <dt>{key}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  )
}

export function Note({ children }: { children: ReactNode }) {
  return <p className="note">{children}</p>
}

export function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <div className="label">{label}</div>
      <div className="stat">{value}</div>
    </div>
  )
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>
}

/** Money arrives as a Decimal string. Format for display only — never for maths. */
export function money(value: string | undefined | null): string {
  if (value === undefined || value === null) return '—'
  const n = Number(value)
  return Number.isFinite(n) ? `$${n.toFixed(2)}` : value
}
