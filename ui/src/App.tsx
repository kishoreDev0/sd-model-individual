import { useState } from 'react'
import { api, ApiError } from './api'
import { ApprovalsCard } from './components/Approvals'
import { Banners, Header } from './components/Header'
import { OfferForm } from './components/OfferForm'
import { ScannersCard } from './components/Scanners'
import {
  AutonomyCard, CapitalCard, CyclesCard, KillSwitchCard, LegalCard, TaxCard, TimeCard,
} from './components/panels'
import { AgentTrace } from './agent/AgentTrace'
import { useAgent } from './useAgent'

const CONFIRM_PHRASE = 'FIRE-THE-KILL-SWITCH'

export default function App() {
  const { data, error, loading, updatedAt, refresh } = useAgent()
  const [fireResult, setFireResult] = useState<string | null>(null)

  const people = Object.keys(data.status?.hours_available ?? {})

  async function fireKillSwitch() {
    const firedBy = window.prompt('Your name — the firing is attributed to you:')
    if (!firedBy) return
    const reason = window.prompt('Why are you firing it?')
    if (!reason) return
    const typed = window.prompt(`Type exactly: ${CONFIRM_PHRASE}`)
    if (typed !== CONFIRM_PHRASE) {
      setFireResult('Phrase did not match — aborted. Nothing was fired.')
      return
    }
    try {
      const report = await api.fireKillSwitch(firedBy, reason)
      setFireResult(
        `Fired (${report.trigger}). Outstanding human steps:\n\n`
        + report.outstanding_human_steps.join('\n\n'),
      )
    } catch (e) {
      setFireResult(e instanceof ApiError ? `Refused: ${e.message}` : String(e))
    }
    void refresh()
  }

  return (
    <>
      <Header
        health={data.health}
        updatedAt={updatedAt}
        loading={loading}
        error={error}
        onRefresh={() => void refresh()}
      />
      <main>
        <Banners health={data.health} />
        {fireResult && (
          <div className="banner bad" style={{ whiteSpace: 'pre-wrap' }}>
            {fireResult}
            <div style={{ marginTop: 10 }}>
              <button onClick={() => setFireResult(null)}>Dismiss</button>
            </div>
          </div>
        )}

        <div className="grid">
          <AgentTrace />
          <CapitalCard status={data.status} />
          <TimeCard status={data.status} />
          <KillSwitchCard status={data.status} onFire={() => void fireKillSwitch()} />
          <AutonomyCard status={data.status} />
          <ApprovalsCard
            approvals={data.status?.pending_approvals ?? []}
            onDecided={() => void refresh()}
          />
          <ScannersCard scan={data.scan} onChanged={() => void refresh()} />
          <LegalCard status={data.status} />
          <TaxCard tax={data.tax} />
          <CyclesCard cycles={data.cycles} />
          <OfferForm people={people} onRecorded={() => void refresh()} />
        </div>
      </main>
    </>
  )
}
