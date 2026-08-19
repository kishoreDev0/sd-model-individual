import { useEffect, useMemo, useState } from 'react'
import {
  BrainIcon,
  FileSearchIcon,
  GlobeIcon,
  PencilLineIcon,
  SearchIcon,
} from 'lucide-react'
import {
  ChainOfThought,
  ChainOfThoughtContent,
  ChainOfThoughtHeader,
  ChainOfThoughtSearchResult,
  ChainOfThoughtSearchResults,
  ChainOfThoughtStep,
} from '@/components/ai-elements/chain-of-thought'
import { Reasoning, ReasoningContent, ReasoningTrigger } from '@/components/ai-elements/reasoning'
import { Source, Sources, SourcesContent, SourcesTrigger } from '@/components/ai-elements/sources'
import { Task, TaskContent, TaskItem, TaskTrigger } from '@/components/ai-elements/task'
import { Terminal } from '@/components/ai-elements/terminal'
import { Tool, ToolContent, ToolHeader, ToolInput, ToolOutput } from '@/components/ai-elements/tool'
import type { AgentHealth, AgentMode, LogView, ModeInfo } from './types'
import { useAgentRun } from './useAgentRun'

const STEP_ICONS: Record<string, typeof SearchIcon> = {
  Planning: BrainIcon,
  Investigating: FileSearchIcon,
  'Listing the options': PencilLineIcon,
  'Drafting the plan': PencilLineIcon,
}

// Fallback only — the real list comes from /agent/health so the two ends can
// never disagree about what a mode does.
const FALLBACK_MODES: ModeInfo[] = [
  {
    key: 'explore',
    label: 'Explore',
    blurb: 'Searches for ways to earn and lists them. Spends nothing.',
    web_access: true,
  },
  {
    key: 'earn',
    label: 'Earn',
    blurb: 'Turns a route you picked into a plan for your approval.',
    web_access: false,
  },
]

const PROMPTS: Record<AgentMode, string[]> = {
  explore: [
    'Find every way we could earn money starting from $10 and 20 hours a week.',
    'What small, legal online jobs could we start this week with no upfront money?',
    'Which bank or fintech sign-up offers are worth it at our capital level?',
  ],
  earn: [
    'Plan the first real step for the highest-rated option, and what it costs.',
    'What capital and hours do we have, and what can we safely start with?',
  ],
}

const KIND_COLOURS: Record<string, string> = {
  start: 'var(--accent-strong, #2563eb)',
  tool: 'var(--muted-fg, #6b7280)',
  result: 'var(--ok, #15803d)',
  done: 'var(--ok, #15803d)',
  error: 'var(--bad, #b91c1c)',
}

export function AgentTrace() {
  const { run, start, stop, isRunning } = useAgentRun()
  const [health, setHealth] = useState<AgentHealth | null>(null)
  const [mode, setMode] = useState<AgentMode>('explore')
  const [view, setView] = useState<LogView>('simple')
  const [question, setQuestion] = useState(PROMPTS.explore[0])

  useEffect(() => {
    fetch('/agent/health')
      .then((r) => r.json())
      .then(setHealth)
      .catch(() => setHealth({ ok: false, base_url: '?', model: '?', error: 'unreachable' }))
  }, [])

  const modes = health?.modes?.length ? health.modes : FALLBACK_MODES
  const current = modes.find((m) => m.key === mode) ?? modes[0]

  const terminalOutput = useMemo(
    () =>
      run.logs
        .map((l) => `${l.at.slice(11, 19)}  ${l.level === 'info' ? '' : `[${l.level}] `}${l.line}`)
        .join('\n'),
    [run.logs],
  )

  const chooseMode = (next: AgentMode) => {
    setMode(next)
    // Swap in a starter question for the new mode, unless it was hand-edited.
    if (PROMPTS.explore.includes(question) || PROMPTS.earn.includes(question)) {
      setQuestion(PROMPTS[next][0])
    }
  }

  return (
    <section className="card wide">
      <h2>
        Assistant
        {health && (
          <span className={`badge ${health.ok ? 'ok' : 'bad'}`}>
            {health.ok ? health.model : 'not running'}
          </span>
        )}
        <div className="spacer" />
        <div className="actions" style={{ margin: 0 }}>
          <button
            onClick={() => setView('simple')}
            className={view === 'simple' ? 'primary' : ''}
            title="Plain English, no technical detail"
          >
            Simple
          </button>
          <button
            onClick={() => setView('detailed')}
            className={view === 'detailed' ? 'primary' : ''}
            title="Every tool call, raw output and log line"
          >
            Detailed
          </button>
        </div>
      </h2>

      {health && !health.ok && (
        <div className="banner bad" style={{ marginBottom: 12 }}>
          The assistant isn't running on this computer. {health.hint}
          <div className="note" style={{ color: 'inherit' }}>
            Nothing is sent anywhere else — it only runs locally.
          </div>
        </div>
      )}

      {/* --- what should it do -------------------------------------------- */}
      <div className="field">
        <label htmlFor="agent-mode">What should it do?</label>
        <div className="actions" id="agent-mode" style={{ marginBottom: 6 }}>
          {modes.map((m) => (
            <button
              key={m.key}
              onClick={() => chooseMode(m.key)}
              className={mode === m.key ? 'primary' : ''}
              disabled={isRunning}
            >
              {m.label}
            </button>
          ))}
        </div>
        <p className="note" style={{ marginTop: 0 }}>
          {current.blurb}
          {current.web_access && (
            <>
              {' '}
              <GlobeIcon size={11} style={{ verticalAlign: -1 }} /> Web searches leave this
              computer; nothing else does.
            </>
          )}
        </p>
      </div>

      <div className="field">
        <label htmlFor="agent-question">Ask it</label>
        <textarea
          id="agent-question"
          rows={2}
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          disabled={isRunning}
        />
      </div>

      <div className="actions" style={{ marginBottom: 8 }}>
        <button
          className="primary"
          onClick={() => void start(question, mode)}
          disabled={isRunning || !health?.ok || question.trim().length < 3}
        >
          {isRunning ? 'Working…' : `Start (${current.label})`}
        </button>
        {isRunning && <button onClick={stop}>Stop</button>}
        {run.status === 'finished' && (
          <span className="muted">took {Math.round(run.seconds)}s</span>
        )}
      </div>

      <div className="actions" style={{ marginBottom: 14 }}>
        {PROMPTS[mode].map((p) => (
          <button key={p} onClick={() => setQuestion(p)} disabled={isRunning}>
            {p.length > 44 ? `${p.slice(0, 44)}…` : p}
          </button>
        ))}
      </div>

      {run.status === 'error' && (
        <div className="banner bad">
          {run.narration.find((n) => n.kind === 'error')?.text ?? run.errorMessage}
        </div>
      )}

      {run.status !== 'idle' && view === 'simple' && (
        <SimpleView run={run} isRunning={isRunning} />
      )}

      {run.status !== 'idle' && view === 'detailed' && (
        <div className="grid" style={{ gridTemplateColumns: 'minmax(0,1fr) minmax(0,1fr)' }}>
          <div style={{ minWidth: 0 }}>
            <ChainOfThought defaultOpen>
              <ChainOfThoughtHeader>How it worked</ChainOfThoughtHeader>
              <ChainOfThoughtContent>
                {run.steps.map((s) => (
                  <ChainOfThoughtStep
                    key={s.label}
                    icon={STEP_ICONS[s.label] ?? SearchIcon}
                    label={s.label}
                    description={s.description}
                    status={s.status}
                  />
                ))}
                {!!run.sources.length && (
                  <ChainOfThoughtSearchResults>
                    {run.sources.map((s) => (
                      <ChainOfThoughtSearchResult key={s.citation}>
                        {s.citation.slice(0, 40)}
                      </ChainOfThoughtSearchResult>
                    ))}
                  </ChainOfThoughtSearchResults>
                )}
              </ChainOfThoughtContent>
            </ChainOfThought>

            {run.thinking && (
              <div style={{ marginTop: 12 }}>
                <Reasoning isStreaming={isRunning} defaultOpen={false}>
                  <ReasoningTrigger />
                  <ReasoningContent>{run.thinking}</ReasoningContent>
                </Reasoning>
              </div>
            )}

            <div style={{ marginTop: 12 }}>
              <Task defaultOpen>
                <TaskTrigger title={`Tool calls (${run.tools.length})`} />
                <TaskContent>
                  {run.tools.length === 0 && <TaskItem>No tools called yet.</TaskItem>}
                  {run.tools.map((t) => (
                    <Tool key={t.id} defaultOpen={false}>
                      <ToolHeader type="dynamic-tool" toolName={t.name} state={t.state} />
                      <ToolContent>
                        <ToolInput input={t.input} />
                        {t.state === 'output-available' && (
                          <ToolOutput
                            output={
                              <pre className="mono" style={{ whiteSpace: 'pre-wrap', margin: 0 }}>
                                {JSON.stringify(t.output, null, 2).slice(0, 4000)}
                              </pre>
                            }
                            errorText={undefined}
                          />
                        )}
                      </ToolContent>
                    </Tool>
                  ))}
                </TaskContent>
              </Task>
            </div>

            {!!run.sources.length && (
              <div style={{ marginTop: 12 }}>
                <Sources>
                  <SourcesTrigger count={run.sources.length} />
                  <SourcesContent>
                    {run.sources.map((s) => (
                      <Source key={s.citation} href={s.source_url || '#'} title={s.citation} />
                    ))}
                  </SourcesContent>
                </Sources>
              </div>
            )}
          </div>

          <div style={{ minWidth: 0 }}>
            <Terminal
              output={terminalOutput || 'waiting for the model…'}
              isStreaming={isRunning}
              autoScroll
            />
            {(run.answer || run.summary) && (
              <div className="card" style={{ marginTop: 12 }}>
                <h2>Draft — for your review</h2>
                <div style={{ whiteSpace: 'pre-wrap', fontSize: 14 }}>
                  {run.answer || run.summary}
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </section>
  )
}

/** Plain-English feed. Renders only sentences the backend wrote for a human —
 *  no JSON, no tool names, no raw logs. */
function SimpleView({
  run,
  isRunning,
}: {
  run: ReturnType<typeof useAgentRun>['run']
  isRunning: boolean
}) {
  return (
    <div className="grid" style={{ gridTemplateColumns: 'minmax(0,1fr)' }}>
      <div className="card">
        <h2>What it's doing</h2>
        <ol style={{ margin: 0, paddingLeft: 18, fontSize: 14, lineHeight: 1.85 }}>
          {run.narration.map((n, i) => (
            <li
              key={`${n.at}-${i}`}
              style={{ color: KIND_COLOURS[n.kind] ?? 'inherit' }}
            >
              {n.text}
            </li>
          ))}
          {isRunning && (
            <li className="muted">
              Still working — this normally takes a few minutes on this computer.
            </li>
          )}
        </ol>
        {!run.narration.length && !isRunning && (
          <p className="muted">Nothing to show yet.</p>
        )}
      </div>

      {(run.answer || run.summary) && (
        <div className="card">
          <h2>{run.mode === 'earn' ? 'The plan — for your approval' : 'What it found'}</h2>
          <div style={{ whiteSpace: 'pre-wrap', fontSize: 14, lineHeight: 1.7 }}>
            {run.answer || run.summary}
          </div>
          <p className="note">
            {run.mode === 'earn'
              ? 'This is a draft plan. Nothing has been bought, opened, or paid for, and nothing will be until you approve it.'
              : 'These are suggestions to check, not advice. Nothing has been started or paid for.'}{' '}
            Figures came from the sources listed under Detailed — worth checking before you act.
          </p>
        </div>
      )}
    </div>
  )
}
