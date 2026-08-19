# Local model agent + trace UI

A local LLM you can watch work: it plans, searches this project's own data,
reads what it finds, and drafts a note — with every step rendered live in the
console at `/ui`.

**Nothing leaves your machine.** The model runs in Ollama on the host. There is
no hosted fallback: if Ollama is down, the agent says so and stops.

## What it can and cannot do

It is a **research assistant over the project's own data**, not an executor.

| Tool | What it does |
|---|---|
| `search_legal_corpus` | Ranks ingested legal passages against a query (bge-m3 semantic, keyword fallback) |
| `read_corpus_document` | Reads one ingested passage in full, by exact citation |
| `list_scanned_strategies` | What the scanners currently see, with provenance |
| `get_agent_status` | Capital, hours, autonomy stage, kill switch, legal-gate health |

Every tool is **read-only**. There is no tool that writes to the ledger, creates
an approval, deploys capital, or sets a `legal_status` — so the design rules hold
unchanged:

- **Rule 1 (real data only):** it cannot produce a number the system acts on.
  Figures it quotes come from tool results, and the trace shows which.
- **Rule 2 (legal gate first):** it cannot classify legality. Only a
  human-authored, lawyer-reviewed rule in `config/legal_rules.yaml` does that.
  The system prompt says so, and the absence of a classifying tool enforces it.

Its output is a draft note for a human to read. The UI labels it as such.

## Setup

```powershell
# 1. Ollama (already installed if `ollama --version` works)
ollama pull qwen3:4b

# 2. Nothing else — the API auto-detects it
curl localhost:8000/agent/health
```

`qwen3:4b` is the default because it handles tool calling well at a size this
machine can actually run. Override with `AGENT_LOCAL_MODEL` / `OLLAMA_BASE_URL`.
`llama3:8b` also works but is noticeably weaker at deciding *which* tool to call.

Containers reach the host's Ollama via `host.docker.internal`, wired in
`docker-compose.yml`. Ollama is deliberately **not** bundled into the image —
that would mean shipping a multi-GB runtime the operator already has.

## Using it

Open **http://localhost:8001/ui/** (dev) and use the *Local model* panel. Or:

```bash
curl -N -X POST localhost:8000/agent/run \
  -H 'content-type: application/json' \
  -d '{"question":"What does the ingested legal corpus say about bank bonuses?"}'
```

`/agent/run` streams server-sent events. `/agent/health` reports whether the
runtime is up and the model pulled.

## What the UI shows

Built on [AI Elements](https://elements.ai-sdk.dev/components) (shadcn/ui +
Tailwind), driven by the event stream:

| Event | Component |
|---|---|
| `step` | `ChainOfThought` — Planning → Investigating → Drafting, with live status |
| `model.thinking` | `Reasoning` — Qwen3's `<think>` blocks, split out of the answer stream |
| `tool.call` / `tool.result` | `Tool` — name, arguments, and full JSON output |
| `sources` | `Sources` + `ChainOfThoughtSearchResults` — citations it relied on |
| `log` | `Terminal` — timestamped raw log |
| `run.finished` | the draft note, labelled *for human review* |

Events are emitted **before** each action, not after, so the UI moves while the
model is still generating.

## Performance, measured

On an i7-1255U (no GPU), a two-turn run took **281 seconds** — about 4½ minutes,
of which the tool call itself was 1.7s. Essentially all the wall-clock time is
token generation on CPU.

That is slow, and it is the reason the trace UI matters rather than a reason to
skip it: without live progress a four-minute run is indistinguishable from a
hang. Budget minutes per question, not seconds.

To go faster: raise `OMP_NUM_THREADS`, or accept a smaller model. Do not expect
interactive latency from CPU inference on a 15 W chip.

## Frontend notes

Adding AI Elements pulled in Tailwind v4, shadcn/ui, and Streamdown.

- **Bundle size.** Streamdown bundles Shiki's full language set, so the build
  emits a ~2 MB main chunk plus many per-language chunks (lazy-loaded). Fine for
  a local two-person console; it would need trimming for anything public.
- **`shiki` override.** `streamdown` wants Shiki 4.x while `@streamdown/code`
  pins 3.x. Two copies means two incompatible type sets and the generated
  `reasoning`/`message` components fail to type-check. `overrides.shiki: "$shiki"`
  in `ui/package.json` forces one copy.
- **`tsconfig.json` keeps a `paths` block** even though it is a solution file.
  `shadcn add` reads the alias from there; without it, files land in a literal
  `./@/components/` directory.
