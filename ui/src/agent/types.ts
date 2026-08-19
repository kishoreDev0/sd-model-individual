/** Trace events streamed by POST /agent/run. Mirrors app/agent/events.py. */

/** What the operator is asked to do. Not dev/prod — that pair already names
 *  which database is live, and reusing it here would eventually get real money
 *  spent by someone who thought they were in a sandbox. */
export type AgentMode = 'explore' | 'earn'

/** Simple hides every JSON blob and raw log; Detailed is the full trace. */
export type LogView = 'simple' | 'detailed'

export interface ModeInfo {
  key: AgentMode
  label: string
  blurb: string
  web_access: boolean
}

/** One plain-English sentence, the only thing Simple view renders. */
export interface Narration {
  at: string
  text: string
  kind: 'start' | 'step' | 'tool' | 'result' | 'sources' | 'done' | 'error'
}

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
  modes?: ModeInfo[]
}

/** Everything the trace view renders, accumulated from the event stream. */
export interface RunState {
  status: 'idle' | 'running' | 'finished' | 'error'
  question: string
  model: string
  mode: AgentMode
  /** Plain-English feed, built from the `plain` field every event carries. */
  narration: Narration[]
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
  mode: 'explore',
  narration: [],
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
