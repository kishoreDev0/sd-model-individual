import { useState } from 'react'
import { api, ApiError } from '../api'
import type { PendingApproval } from '../types'
import { Badge, Card, Empty, Note } from './primitives'

/** Parses `amount_usd=1.50, external_ref=TXN1` into an object. */
function parseResult(raw: string): Record<string, string> | null {
  const out: Record<string, string> = {}
  for (const pair of raw.split(',')) {
    const [key, ...rest] = pair.split('=')
    const value = rest.join('=').trim()
    if (key?.trim() && value) out[key.trim()] = value
  }
  return Object.keys(out).length ? out : null
}

function ApprovalRow({ approval, onDecided }: { approval: PendingApproval; onDecided: () => void }) {
  const [by, setBy] = useState('')
  const [note, setNote] = useState('')
  const [result, setResult] = useState('')
  const [message, setMessage] = useState<{ text: string; bad: boolean } | null>(null)
  const [busy, setBusy] = useState(false)

  async function decide(approve: boolean) {
    if (!by.trim()) {
      setMessage({ text: 'Your name is required — every decision is attributed.', bad: true })
      return
    }
    setBusy(true)
    setMessage(null)
    try {
      const res = await api.decide(approval.id, {
        approve, decided_by: by.trim(), note, result: parseResult(result),
      })
      setMessage({ text: `recorded: ${res.status}`, bad: false })
      setTimeout(onDecided, 500)
    } catch (e) {
      setMessage({ text: e instanceof ApiError ? e.message : String(e), bad: true })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="approval">
      <div className="muted" style={{ fontSize: 12 }}>
        {approval.kind} · {approval.person} · <code>{approval.subject}</code>
      </div>
      <div style={{ margin: '6px 0 10px' }}>{approval.summary}</div>
      <div className="two" style={{ marginBottom: 8 }}>
        <input
          placeholder="your name (required)"
          value={by}
          onChange={(e) => setBy(e.target.value)}
        />
        <input placeholder="note" value={note} onChange={(e) => setNote(e.target.value)} />
      </div>
      <input
        style={{ marginBottom: 8 }}
        placeholder="observed result, e.g. amount_usd=1.50, external_ref=TXN1"
        value={result}
        onChange={(e) => setResult(e.target.value)}
      />
      <div className="actions">
        <button className="primary" disabled={busy} onClick={() => void decide(true)}>Approve</button>
        <button className="danger" disabled={busy} onClick={() => void decide(false)}>Reject</button>
        {message && <span className={message.bad ? 'err' : 'muted'}>{message.text}</span>}
      </div>
    </div>
  )
}

export function ApprovalsCard(
  { approvals, onDecided }: { approvals: PendingApproval[]; onDecided: () => void },
) {
  return (
    <Card
      title="Pending approvals"
      wide
      badge={approvals.length ? <Badge tone="warn">{approvals.length} pending</Badge> : undefined}
    >
      {approvals.length
        ? approvals.map((a) => <ApprovalRow key={a.id} approval={a} onDecided={onDecided} />)
        : <Empty>Nothing awaiting a decision.</Empty>}
      <Note>
        Nothing blocked here proceeds without a decision recorded against a named
        human. A rejection and a timeout are both refusals, and decisions are final.
        Report what you actually observed in the result field — it is written to the
        ledger verbatim.
      </Note>
    </Card>
  )
}
