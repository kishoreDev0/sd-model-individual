import { useState } from 'react'
import { api, ApiError } from '../api'
import type { Scan } from '../types'
import { Badge, Card, Empty, Note, money } from './primitives'

export function ScannersCard({ scan, onChanged }: { scan: Scan | null; onChanged: () => void }) {
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<{ text: string; bad: boolean } | null>(null)

  async function dryRun() {
    setBusy(true)
    setMessage(null)
    try {
      const report = await api.dryRunCycle()
      setMessage({
        bad: report.halted,
        text: report.halted
          ? 'Cycle aborted — the kill switch is in control.'
          : `Dry run complete. Plan feasible: ${report.plan?.feasible}. ${report.plan?.reason ?? ''}`,
      })
      onChanged()
    } catch (e) {
      setMessage({ text: e instanceof ApiError ? e.message : String(e), bad: true })
    } finally {
      setBusy(false)
    }
  }

  return (
    <Card title="Scanners" wide>
      <div className="scroll">
        <table>
          <thead>
            <tr><th>Scanner</th><th>Ran</th><th>Found</th><th>Sources</th><th>Notes</th></tr>
          </thead>
          <tbody>
            {(scan?.results ?? []).map((r) => (
              <tr key={r.scanner}>
                <td><code>{r.scanner}</code></td>
                <td><Badge tone={r.ran ? 'ok' : 'neutral'}>{r.ran ? 'yes' : 'no'}</Badge></td>
                <td>{r.found}</td>
                <td className="mono">{r.sources_used.join(', ') || '—'}</td>
                <td className="muted">{r.disabled_reason ?? r.warnings.join(' · ')}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {!!scan?.strategies.length && (
        <>
          <h2 style={{ marginTop: 18 }}>Strategies found</h2>
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Key</th><th>Person</th><th>Kind</th><th>Capital</th>
                  <th>Hours</th><th>Expected</th><th>Conf.</th><th>Observed by</th>
                </tr>
              </thead>
              <tbody>
                {scan.strategies.map((s) => (
                  <tr key={s.strategy_key}>
                    <td><code>{s.strategy_key}</code></td>
                    <td>{s.person}</td>
                    <td>{s.resource_kind}</td>
                    <td>{money(s.capital_required_usd)}</td>
                    <td>{s.time_required_hrs}</td>
                    <td>{money(s.expected_return_usd)}</td>
                    <td>{s.confidence}</td>
                    <td>{s.observed_by}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}

      {scan && !scan.strategies.length && <Empty>No strategies — nothing is invented to fill the gap.</Empty>}

      <div className="actions" style={{ marginTop: 12 }}>
        <button onClick={onChanged} disabled={busy}>Re-scan</button>
        <button onClick={() => void dryRun()} disabled={busy}>
          {busy ? 'Running…' : 'Run dry-run cycle'}
        </button>
        {message && <span className={message.bad ? 'err' : 'muted'}>{message.text}</span>}
      </div>

      <Note>
        Scanning is read-only. A dry-run cycle scans, gates and solves, and moves
        nothing. <strong>Live execution is CLI-only</strong> — no HTTP route to it
        exists, and a test asserts that against the OpenAPI schema.
      </Note>
    </Card>
  )
}
