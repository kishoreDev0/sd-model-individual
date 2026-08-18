import { useCallback, useEffect, useState } from 'react'
import { api } from './api'
import type { CycleRow, Health, Scan, Status, TaxReport } from './types'

export interface AgentData {
  health: Health | null
  status: Status | null
  scan: Scan | null
  tax: TaxReport | null
  cycles: CycleRow[]
}

const EMPTY: AgentData = { health: null, status: null, scan: null, tax: null, cycles: [] }

export function useAgent(intervalMs = 15000) {
  const [data, setData] = useState<AgentData>(EMPTY)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null)

  const refresh = useCallback(async () => {
    setLoading(true)
    try {
      // Settled rather than all: a single failing panel should degrade that
      // panel, not blank the console. Diagnosing a broken agent is exactly when
      // you need the rest of the screen.
      const [health, status, scan, tax, cycles] = await Promise.allSettled([
        api.health(), api.status(), api.scan(), api.tax(), api.cycles(),
      ])
      const value = <T,>(r: PromiseSettledResult<T>): T | null =>
        r.status === 'fulfilled' ? r.value : null

      setData({
        health: value(health),
        status: value(status),
        scan: value(scan),
        tax: value(tax),
        cycles: value(cycles)?.cycles ?? [],
      })
      const failures = [health, status, scan, tax, cycles]
        .filter((r): r is PromiseRejectedResult => r.status === 'rejected')
      setError(failures.length ? failures.map((f) => String(f.reason?.message ?? f.reason)).join(' · ') : null)
      setUpdatedAt(new Date())
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void refresh()
    const timer = setInterval(() => void refresh(), intervalMs)
    return () => clearInterval(timer)
  }, [refresh, intervalMs])

  return { data, error, loading, updatedAt, refresh }
}
