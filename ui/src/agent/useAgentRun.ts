import { useCallback, useRef, useState } from 'react'
import {
  EMPTY_RUN,
  type AgentMode,
  type LogLine,
  type Narration,
  type RunState,
  type StepStatus,
  type TraceEvent,
} from './types'

/** Maps an event type onto the narration kind the Simple feed colours by. */
const NARRATION_KIND: Record<string, Narration['kind']> = {
  'run.started': 'start',
  step: 'step',
  'tool.call': 'tool',
  'tool.result': 'result',
  sources: 'sources',
  'run.finished': 'done',
  'run.error': 'error',
}

/**
 * Drives POST /agent/run and folds its SSE stream into render state.
 *
 * `fetch` + a manual SSE parse rather than `EventSource`, because EventSource
 * cannot issue a POST and the run needs a request body. The reducer applies each
 * event as it arrives so the UI moves while the local model is still generating —
 * on a CPU-only box that's most of the wall clock.
 */
export function useAgentRun() {
  const [run, setRun] = useState<RunState>(EMPTY_RUN)
  const abortRef = useRef<AbortController | null>(null)

  const stop = useCallback(() => {
    abortRef.current?.abort()
    abortRef.current = null
    setRun((r) => (r.status === 'running' ? { ...r, status: 'finished' } : r))
  }, [])

  const start = useCallback(async (question: string, mode: AgentMode = 'explore') => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller

    setRun({ ...EMPTY_RUN, status: 'running', question, mode })

    let response: Response
    try {
      response = await fetch('/agent/run', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ question, mode }),
        signal: controller.signal,
      })
    } catch (e) {
      setRun((r) => ({ ...r, status: 'error', errorMessage: String(e) }))
      return
    }

    if (!response.ok || !response.body) {
      setRun((r) => ({
        ...r,
        status: 'error',
        errorMessage: `/agent/run returned ${response.status}`,
      }))
      return
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''

    try {
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        // SSE frames are separated by a blank line; a frame may split across reads.
        const frames = buffer.split('\n\n')
        buffer = frames.pop() ?? ''
        for (const frame of frames) {
          const line = frame.split('\n').find((l) => l.startsWith('data: '))
          if (!line) continue
          try {
            setRun((r) => apply(r, JSON.parse(line.slice(6)) as TraceEvent))
          } catch {
            // A malformed frame shouldn't kill the run — keep reading.
          }
        }
      }
      setRun((r) => (r.status === 'running' ? { ...r, status: 'finished' } : r))
    } catch (e) {
      if ((e as Error).name !== 'AbortError') {
        setRun((r) => ({ ...r, status: 'error', errorMessage: String(e) }))
      }
    }
  }, [])

  return { run, start, stop, isRunning: run.status === 'running' }
}

function apply(state: RunState, event: TraceEvent): RunState {
  // Every event may carry one plain sentence. Collect it first, so Simple view
  // stays complete no matter which branch below handles the structured payload.
  const plain = typeof event.plain === 'string' ? event.plain.trim() : ''
  if (plain) {
    const kind = NARRATION_KIND[event.type] ?? 'step'
    const last = state.narration[state.narration.length - 1]
    // Steps fire twice (active, then complete) with the same sentence; showing
    // it twice reads like the agent repeated itself.
    if (!last || last.text !== plain) {
      state = { ...state, narration: [...state.narration, { at: event.at, text: plain, kind }] }
    }
  }

  switch (event.type) {
    case 'run.started':
      return { ...state, model: String(event.model ?? ''), status: 'running' }

    case 'step': {
      const label = String(event.label)
      const status = String(event.status) as StepStatus
      const description = String(event.description ?? '')
      const existing = state.steps.findIndex((s) => s.label === label)
      const steps = [...state.steps]
      if (existing >= 0) {
        steps[existing] = { ...steps[existing], status, description: description || steps[existing].description }
      } else {
        steps.push({ label, status, description })
      }
      return { ...state, steps }
    }

    case 'model.thinking':
      return { ...state, thinking: state.thinking + String(event.delta ?? '') }

    case 'model.text':
      return { ...state, answer: state.answer + String(event.delta ?? '') }

    case 'tool.call':
      return {
        ...state,
        tools: [
          ...state.tools,
          {
            id: String(event.id),
            name: String(event.name),
            input: (event.input ?? {}) as Record<string, unknown>,
            state: 'input-available',
          },
        ],
      }

    case 'tool.result':
      return {
        ...state,
        tools: state.tools.map((t) =>
          t.id === event.id
            ? { ...t, state: 'output-available', output: event.output, seconds: Number(event.seconds) }
            : t,
        ),
      }

    case 'sources':
      return { ...state, sources: (event.items ?? []) as RunState['sources'] }

    case 'log': {
      const entry: LogLine = {
        line: String(event.line),
        level: (event.level as LogLine['level']) ?? 'info',
        at: event.at,
      }
      return { ...state, logs: [...state.logs, entry] }
    }

    case 'run.finished':
      return {
        ...state,
        status: 'finished',
        summary: String(event.summary ?? ''),
        iterations: Number(event.iterations ?? 0),
        seconds: Number(event.seconds ?? 0),
      }

    case 'run.error':
      return { ...state, status: 'error', errorMessage: String(event.message ?? 'unknown error') }

    default:
      return state
  }
}
