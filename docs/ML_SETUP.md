# Optional ML extras — setup

Two small models that help a **human** work faster. Neither may produce a number
the system acts on; see "Why this is allowed" at the bottom.

| Model | Job | Size | Licence |
|---|---|---|---|
| `urchade/gliner_multi-v2.1` | pull offer fields out of pasted text, as verifiable character spans | ~500 MB | Apache 2.0 |
| `BAAI/bge-m3` | retrieve relevant passages from `legal_corpus` | ~2.2 GB | MIT |

Both run on CPU. There is no GPU path worth taking on an Iris Xe — token
generation is memory-bandwidth-bound and the iGPU shares the same bus.

## 1. Point the weight cache outside OneDrive

**Do this first.** This project lives under `OneDrive\Documents\`, and the default
Hugging Face cache would put several GB inside a synced folder.

```powershell
[Environment]::SetEnvironmentVariable("HF_HOME", "C:\hf-cache", "User")
```

Open a new shell afterwards so it takes effect, or set `$env:HF_HOME` for the
current one. `scripts/check_ml_models.py` warns you if the cache is still inside
OneDrive.

## 2. Install into the local venv only

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements-ml.txt `
    --extra-index-url https://download.pytorch.org/whl/cpu
```

The `--extra-index-url` matters: the default PyPI `torch` wheel pulls roughly
2.5 GB of CUDA libraries that an Iris Xe cannot use.

These deps are **not** in `requirements.txt` and **not** in the Dockerfile, on
purpose. Torch would add about a gigabyte to an image whose API, solver,
execution engine and kill switch never import it. Run these models on the host
and let the API call them; do not put them in the container.

### Two Windows warnings you will see

**`hf_xet` not installed.** Both model repos are Xet-backed; without this package
the download falls back to plain HTTP and is slower. It is in
`requirements-ml.txt`, so this only appears if you installed before that was
added.

**Symlinks not supported.** The Hugging Face cache normally symlinks to
deduplicate blobs. Windows blocks that unless Developer Mode is on or Python runs
as administrator, so the cache falls back to copying files and uses more disk.
With ~2.7 GB of weights and 100 GB+ free this is harmless — accept it, or enable
Developer Mode if you want the tidier cache. To silence the warning:

```powershell
[Environment]::SetEnvironmentVariable("HF_HUB_DISABLE_SYMLINKS_WARNING", "1", "User")
```

Neither is an error, but PowerShell renders any stderr from `python.exe` as a red
`NativeCommandError` block. That is a PowerShell artifact, not a failure — check
the exit code, not the colour.

## 3. Verify

```powershell
.\venv\Scripts\python.exe scripts\check_ml_models.py              # GLiNER only
.\venv\Scripts\python.exe scripts\check_ml_models.py --retriever  # + bge-m3
```

First run downloads weights. The script prints per-stage timings, and for every
extracted field it prints whether the value is a **literal substring of the
source text** at the reported offsets. If any row says `NO`, the guardrail below
would reject that field.

## Measured on this machine

i7-1255U, 16 GB LPDDR4x-4267, Iris Xe (128 MB dedicated, shares system RAM).
Figures from `scripts/check_ml_models.py`, weights already cached, Docker stacks
running in the background:

| Workload | Measured |
|---|---|
| GLiNER model load | **18.3s** (one-off per process) |
| GLiNER inference, 58-word offer | **1.8–2.2s** |
| bge-m3 model load | **9.8s** (one-off per process) |
| bge-m3 embed 3 short passages | **1.9s–10.2s** across runs |
| bge-m3 embed 1 query | **0.2–0.3s** |

First run adds the download: GLiNER took 441s total because it also pulls
`microsoft/mdeberta-v3-base`, bge-m3 took 97s. Those are download times, not load
times.

Note the spread on passage embedding — 1.9s in one run, 10.2s in the next, same
input. That is a 15 W chip thermal-throttling and competing with Docker. Budget
for the slow end, and load models once per process rather than per request.

The generative-model figures below remain estimates from memory bandwidth
(~68 GB/s theoretical, 40–60% realised), not measurements:

| Workload | Estimated |
|---|---|
| A 3.8B generative model, Q4 | 10–15 tok/s → 30–60s per page |
| An 8B generative model, Q4 | 5–8 tok/s |

`OMP_NUM_THREADS=4` was used. The 1255U is 2 performance plus 8 efficiency cores
and the E-cores frequently do not help; worth measuring against 12 if you care.

## Extraction accuracy — read this before trusting it

On the synthetic offer in the smoke test, with the labels shipped in that script:

| Label | Result |
|---|---|
| `bank or provider name` | `"Northbridge Bank"` (0.947) — correct |
| `offer end date` | `"30 September 2026"` (0.970) — correct |
| `annual percentage yield` | `"4.25% AER variable"` (0.742) — correct |
| `bonus amount` | `"$50"` (0.582) — correct, **but also `"$500"` twice (0.657, 0.610)**, which is the minimum deposit |
| `minimum deposit amount` | **nothing matched** |
| `holding period` | **nothing matched** |

So the two fields the solver most needs — `capital_required_usd` (minimum deposit)
and `horizon_days` (holding period) — both failed, and the false positives on
`bonus amount` scored **higher** than the true one.

The consequence for design: **GLiNER must not pre-fill fields.** A pre-filled form
invites rubber-stamping, and `$500` labelled "bonus amount" with 0.657 confidence
is exactly the error a tired human approves. Instead it should surface *candidate
spans* and the human assigns each one to a field. The model narrows where to look;
it does not decide.

Worth trying before investing further:

1. **Reword the labels.** GLiNER is very sensitive to phrasing — `"amount you must
   deposit to qualify"` may work where `"minimum deposit amount"` did not.
2. **Use a regex for the numbers instead.** Currency, percentage and duration
   patterns are deterministic, instant, free, and inherently span-grounded. Keep
   GLiNER only for the fuzzy fields (provider name, dates) where it scored 0.94+.

Option 2 is probably the right answer for the numeric fields. The measurement
argues against using a model where a regex is both more reliable and more
auditable.

## Retrieval accuracy

bge-m3 ranked the fixtures correctly and with clear separation: the relevant
placeholder scored 0.616, the loosely-related one 0.377, the deliberately
irrelevant control 0.213. It did its job.

## Why a generative model is not in this list

`numind/NuExtract-1.5` and similar are good at schema-filling, but on this
hardware a generative pass is 30–60s per page and it buys nothing over span
extraction — because the guardrail requires span-grounded values anyway. Revisit
only if mapping GLiNER spans to fields proves too fiddly in practice.

For the legal side, a summariser would actively fight the design: rule 2 makes the
gate fail-closed and only humans author rules. Retrieval hands you the paragraph;
a summary would interpose a paraphrase between you and the statute.

## Why this is allowed under the design rules

Rule 1 is "real data only". A model that emits `"apy_pct": 7.5` when the page says
5.5 breaks it silently. So:

> Every numeric value a model proposes must be verified as a **literal substring
> of the source text**, with a character offset, before it can appear in a draft
> record. Anything that fails verification is dropped, not corrected.

And the model is a **typing assistant, not a data source**:

- It writes nothing. It returns a draft to the existing
  `POST /admin/manual-offers/...` endpoint, which already rejects incomplete
  records.
- `SourceType` gains no new member. Provenance stays the URL plus the human who
  confirmed the observation — because a human still asserts every number.
- The retriever generates no text at all, so there is nothing to verify.

`tests/test_design_rules.py` asserts `SourceType` has exactly
`MANUAL_ENTRY | LIVE_API | PUBLIC_FEED`, so adding an "extracted by a model"
provenance path would fail the suite. That is intentional.
