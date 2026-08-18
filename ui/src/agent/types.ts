/** Trace events streamed by POST /agent/run. Mirrors app/agent/events.py. */

export type TraceEventType =
  | 'run.started'
  | 'step'
  | 'model.thinking'
  | 'model.text'
  | 'tool.call'
  | 'tool.result'
  | 'sources'
  | 'log'
  | 'run.finished'
  | 'run.error'

export interface TraceEvent {
  type: TraceEventType
  at: string
  [key: string]: unknown
}

export type StepStatus = 'pending' | 'active' | 'complete'

export interface AgentStep {
  label: string
  status: StepStatus
  description: string
}

export interface ToolInvocation {
  id: string
  name: string
  input: Record<string, unknown>
  /** `output-available` once the result lands; matches the Tool component's states. */
  state: 'input-available' | 'output-available'
  output?: unknown
  seconds?: number
}

export interface SourceRef {
  citation: string
  source_url: string
  score?: number
}

export interface LogLine {
  line: string
  level: 'info' | 'warn' | 'error'
  at: string
}

export interface AgentHealth {
  ok: boolean
  base_url: string
  model: string
  installed?: string[]
  error?: string
  hint?: string | null
}

/** Everything the trace view renders, accumulated from the event stream. */
export interface RunState {
  status: 'idle' | 'running' | 'finished' | 'error'
  question: string
  model: string
  steps: AgentStep[]
  thinking: string
  answer: string
  tools: ToolInvocation[]
  sources: SourceRef[]
  logs: LogLine[]
  summary: string
  errorMessage: string
  iterations: number
  seconds: number
}

export const EMPTY_RUN: RunState = {
  status: 'idle',
  question: '',
  model: '',
  steps: [],
  thinking: '',
  answer: '',
  tools: [],
  sources: [],
  logs: [],
  summary: '',
  errorMessage: '',
  iterations: 0,
  seconds: 0,
}
