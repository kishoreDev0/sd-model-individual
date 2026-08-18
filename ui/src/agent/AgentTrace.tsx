import { useEffect, useState } from 'react'
import {
  BrainIcon,
  FileSearchIcon,
  PencilLineIcon,
  SearchIcon,
  WrenchIcon,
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
import type { AgentHealth } from './types'
import { useAgentRun } from './useAgentRun'

const STEP_ICONS: Record<string, typeof SearchIcon> = {
  Planning: BrainIcon,
  Investigating: FileSearchIcon,
  'Drafting note': PencilLineIcon,
}

const EXAMPLES = [
  'What capital and hours does the agent currently have available?',
  'What does the ingested legal corpus say about bank sign-up bonuses?',
  'Which strategies have the scanners found, and who observed each one?',
]

export function AgentTrace() {
  const { run, start, stop, isRunning } = useAgentRun()
  const [question, setQuestion] = useState(EXAMPLES[0])
  const [health, setHealth] = useState<AgentHealth | null>(null)

  useEffect(() => {
    fetch('/agent/health')
      .then((r) => r.json())
      .then(setHealth)
      .catch(() => setHealth({ ok: false, base_url: '?', model: '?', error: 'unreachable' }))
  }, [])

  const terminalOutput = run.logs
    .map((l) => `${l.at.slice(11, 19)}  ${l.level === 'info' ? '' : `[${l.level}] `}${l.line}`)
    .join('\n')

  return (
    <section className="card wide">
      <h2>
        Local model
        {health && (
          <span className={`badge ${health.ok ? 'ok' : 'bad'}`}>
            {health.ok ? health.model : 'unavailable'}
          </span>
        )}
      </h2>

      {health && !health.ok && (
        <div className="banner bad" style={{ marginBottom: 12 }}>
          {health.error ?? 'Local model not available.'} {health.hint}
          <div className="note" style={{ color: 'inherit' }}>
            This agent has no remote fallback by design — nothing is sent off this machine.
          </div>
        </div>
      )}

      <div className="field">
        <label htmlFor="agent-question">Ask the local model to investigate</label>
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
          onClick={() => void start(question)}
          disabled={isRunning || !health?.ok || question.trim().length < 3}
        >
          {isRunning ? 'Running…' : 'Run'}
        </button>
        {isRunning && <button onClick={stop}>Stop</button>}
        {run.status === 'finished' && (
          <span className="muted">
            {run.iterations} turn(s) · {run.seconds}s
          </span>
        )}
      </div>
      <div className="actions" style={{ marginBottom: 14 }}>
        {EXAMPLES.map((example) => (
          <button key={example} onClick={() => setQuestion(example)} disabled={isRunning}>
            {example.length > 46 ? `${example.slice(0, 46)}…` : example}
          </button>
        ))}
      </div>

      {run.status === 'error' && <div className="banner bad">{run.errorMessage}</div>}

      {run.status !== 'idle' && (
        <div className="grid" style={{ gridTemplateColumns: 'minmax(0,1fr) minmax(0,1fr)' }}>
          {/* --- left: what it explored ------------------------------------ */}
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
                        {s.citation}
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

          {/* --- right: raw log + draft ------------------------------------ */}
          <div style={{ minWidth: 0 }}>
            <Terminal
              output={terminalOutput || 'waiting for the local model…'}
              isStreaming={isRunning}
              autoScroll
            />
            {(run.answer || run.summary) && (
              <div className="card" style={{ marginTop: 12 }}>
                <h2>
                  <WrenchIcon size={12} /> Draft note — for human review
                </h2>
                <div style={{ whiteSpace: 'pre-wrap', fontSize: 14 }}>
                  {run.answer || run.summary}
                </div>
                <p className="note">
                  This is a research note produced by a local model, not a determination.
                  It sets no <code>legal_status</code>, writes nothing to the ledger, and
                  cannot approve or execute anything. Every figure in it should be checked
                  against the tool output on the left.
                </p>
              </div>
            )}
          </div>
        </div>
      )}
    </section>
  )
}
