import { useState } from 'react'
import { api, ApiError } from '../api'
import { Card, Note } from './primitives'

const KINDS = ['BANK_BONUS', 'SIGNUP_BONUS', 'REFERRAL', 'FD', 'HYSA', 'STAKING', 'LENDING', 'MMF']
const NUMERIC = [
  'capital_required_usd', 'horizon_days', 'payout_usd',
  'apy_pct', 'return_stddev_usd', 'confidence',
]

export function OfferForm({ people, onRecorded }: { people: string[]; onRecorded: () => void }) {
  const [message, setMessage] = useState<{ text: string; bad: boolean } | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const record: Record<string, unknown> = {}
    for (const [key, value] of new FormData(form).entries()) {
      if (String(value).trim() !== '') record[key] = value
    }
    // `datetime-local` yields no timezone; the API rejects a naive timestamp, and
    // rightly so — an observation window has to be unambiguous.
    if (typeof record.observed_at === 'string') {
      record.observed_at = new Date(record.observed_at).toISOString()
    }
    for (const key of NUMERIC) {
      if (record[key] !== undefined) record[key] = Number(record[key])
    }
    record.id = `offer-${Date.now().toString(36)}`

    setBusy(true)
    setMessage(null)
    try {
      const res = await api.recordOffer(record)
      setMessage({ text: `recorded ${res.record.id}`, bad: false })
      form.reset()
      onRecorded()
    } catch (e) {
      setMessage({ text: e instanceof ApiError ? e.message : String(e), bad: true })
    } finally {
      setBusy(false)
    }
  }

  return (
    <Card title="Record a real observed offer" wide>
      <p className="muted" style={{ marginTop: 0 }}>
        Only enter something you have personally seen, at a URL you can reopen.
        Every field is validated server-side; nothing is inferred or defaulted.
      </p>
      <form onSubmit={(e) => void submit(e)}>
        <div className="two">
          <div className="field">
            <label htmlFor="title">Title</label>
            <input id="title" name="title" required placeholder="Bank X signup bonus" />
          </div>
          <div className="field">
            <label htmlFor="provider">Provider</label>
            <input id="provider" name="provider" placeholder="Bank X" />
          </div>
        </div>
        <div className="two">
          <div className="field">
            <label htmlFor="kind">Kind</label>
            <select id="kind" name="kind">
              {KINDS.map((k) => <option key={k}>{k}</option>)}
            </select>
          </div>
          <div className="field">
            <label htmlFor="person">Person</label>
            <select id="person" name="person">
              {people.map((p) => <option key={p}>{p}</option>)}
            </select>
          </div>
        </div>
        <div className="two">
          <div className="field">
            <label htmlFor="capital">Capital required (USD)</label>
            <input id="capital" name="capital_required_usd" type="number" step="0.01" required />
          </div>
          <div className="field">
            <label htmlFor="horizon">Horizon (days)</label>
            <input id="horizon" name="horizon_days" type="number" required />
          </div>
        </div>
        <div className="two">
          <div className="field">
            <label htmlFor="payout">Payout (USD) — fixed bonus</label>
            <input id="payout" name="payout_usd" type="number" step="0.01" />
          </div>
          <div className="field">
            <label htmlFor="apy">…or APY %</label>
            <input id="apy" name="apy_pct" type="number" step="0.01" />
          </div>
        </div>
        <div className="two">
          <div className="field">
            <label htmlFor="stddev">Return std-dev (USD) — required for variable rates</label>
            <input id="stddev" name="return_stddev_usd" type="number" step="0.01" />
          </div>
          <div className="field">
            <label htmlFor="confidence">Confidence 0–1</label>
            <input id="confidence" name="confidence" type="number" step="0.05" min="0" max="1" required />
          </div>
        </div>
        <div className="two">
          <div className="field">
            <label htmlFor="url">Source URL — where you saw it</label>
            <input id="url" name="source_url" type="url" required placeholder="https://…" />
          </div>
          <div className="field">
            <label htmlFor="observed_at">Observed at</label>
            <input id="observed_at" name="observed_at" type="datetime-local" required />
          </div>
        </div>
        <div className="two">
          <div className="field">
            <label htmlFor="observed_by">Observed by</label>
            <select id="observed_by" name="observed_by">
              {people.map((p) => <option key={p}>{p}</option>)}
            </select>
          </div>
          <div className="field">
            <label htmlFor="jurisdiction">Jurisdiction</label>
            <input id="jurisdiction" name="jurisdiction" defaultValue="IN" maxLength={2} required />
          </div>
        </div>
        <div className="actions">
          <button className="primary" type="submit" disabled={busy || !people.length}>
            {busy ? 'Recording…' : 'Record offer'}
          </button>
          {message && <span className={message.bad ? 'err' : 'muted'}>{message.text}</span>}
        </div>
      </form>
      <Note>
        Give <em>either</em> a fixed payout <em>or</em> an APY, never both. Variable-rate
        kinds (STAKING, LENDING, MMF) require a std-dev — it is never assumed to be
        zero. Recording an offer is a factual claim that you saw it.
      </Note>
    </Card>
  )
}
