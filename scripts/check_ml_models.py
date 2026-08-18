"""Verify the optional ML extras work on this machine, and how fast.

    python scripts/check_ml_models.py            # GLiNER only (~500 MB download)
    python scripts/check_ml_models.py --retriever # also bge-m3 (~2.2 GB download)

Nothing here touches the agent's database, config or ledger. It loads the models,
runs them on clearly-labelled synthetic fixtures, and prints timings so you know
what to expect before wiring them into anything.

The fixtures below are FIXTURES. The offer text is invented for this script and
must never be entered as a real observation. The "legal" passages are explicit
placeholders — this file contains no statutory text, real or paraphrased.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

# --------------------------------------------------------------------- fixtures
# Synthetic offer text. Deliberately messy, the way a real page reads.
OFFER_FIXTURE = """
Open a new Everyday Saver with Northbridge Bank and get a $50 welcome bonus.
To qualify you must deposit at least $500 of new money within 30 days of opening
and keep the balance above $500 for 90 days. Interest is paid at 4.25% AER
variable on balances up to $10,000. Offer ends 30 September 2026. Terms apply.
"""

# What a human wants pulled out of an offer page, phrased as GLiNER labels.
OFFER_LABELS = [
    "bank or provider name",
    "bonus amount",
    "minimum deposit amount",
    "annual percentage yield",
    "holding period",
    "offer end date",
]

# PLACEHOLDER passages. Not legal text. They exist only to show that ranking
# separates a relevant passage from an irrelevant one.
CORPUS_FIXTURE = [
    (
        "PLACEHOLDER-A",
        "PLACEHOLDER PASSAGE, NOT LEGAL TEXT. This document would describe how a "
        "one-off cash incentive paid by a bank for opening an account is "
        "characterised for tax purposes, and under which head it is reported.",
    ),
    (
        "PLACEHOLDER-B",
        "PLACEHOLDER PASSAGE, NOT LEGAL TEXT. This document would describe limits "
        "on remitting funds abroad by a resident individual and the reporting a "
        "bank must perform.",
    ),
    (
        "PLACEHOLDER-C",
        "PLACEHOLDER PASSAGE, NOT LEGAL TEXT. This document is about the "
        "maintenance schedule for municipal water pumps and is included only as "
        "an obviously irrelevant control.",
    ),
]

QUERY = "how is a bank account opening bonus taxed"


def _banner(text: str) -> None:
    print(f"\n{'=' * 70}\n{text}\n{'=' * 70}")


def check_gliner() -> int:
    _banner("GLiNER — span extraction (urchade/gliner_multi-v2.1)")
    try:
        from gliner import GLiNER
    except ImportError:
        print("gliner is not installed. See requirements-ml.txt.", file=sys.stderr)
        return 1

    t0 = time.perf_counter()
    model = GLiNER.from_pretrained("urchade/gliner_multi-v2.1")
    load_s = time.perf_counter() - t0

    t0 = time.perf_counter()
    entities = model.predict_entities(OFFER_FIXTURE, OFFER_LABELS, threshold=0.4)
    infer_s = time.perf_counter() - t0

    print(f"model load : {load_s:6.2f}s  (one-off per process)")
    print(f"inference  : {infer_s:6.2f}s  for {len(OFFER_FIXTURE.split())} words\n")

    if not entities:
        print("no spans found — the model loaded but extracted nothing")
        return 1

    print(f"{'label':<26} {'text':<22} {'span':>12}  verified")
    print("-" * 70)
    all_verified = True
    for e in sorted(entities, key=lambda x: x["start"]):
        start, end = e["start"], e["end"]
        # THE GUARDRAIL: the extracted text must be the literal source substring.
        # A generative model can emit a plausible number that is not in the
        # document; a span cannot, and this proves it per field.
        verified = OFFER_FIXTURE[start:end] == e["text"]
        all_verified &= verified
        print(
            f"{e['label']:<26} {e['text'][:22]:<22} {f'[{start}:{end}]':>12}  "
            f"{'yes' if verified else 'NO'}"
        )

    print(
        "\nEvery value above is a character range in the source text, so it can be "
        "\nchecked against the page it came from. That is what makes this usable "
        "\nunder the 'real data only' rule."
    )
    return 0 if all_verified else 1


def check_retriever() -> int:
    _banner("bge-m3 — passage retrieval (BAAI/bge-m3)")
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError:
        print("sentence-transformers is not installed.", file=sys.stderr)
        return 1

    t0 = time.perf_counter()
    model = SentenceTransformer("BAAI/bge-m3")
    load_s = time.perf_counter() - t0

    passages = [body for _, body in CORPUS_FIXTURE]
    t0 = time.perf_counter()
    passage_vectors = model.encode(passages, normalize_embeddings=True)
    embed_s = time.perf_counter() - t0

    t0 = time.perf_counter()
    query_vector = model.encode([QUERY], normalize_embeddings=True)[0]
    query_s = time.perf_counter() - t0

    print(f"model load     : {load_s:6.2f}s  (one-off per process)")
    print(f"embed {len(passages)} passages: {embed_s:6.2f}s")
    print(f"embed 1 query  : {query_s:6.2f}s\n")
    print(f"query: {QUERY!r}\n")

    scores = passage_vectors @ query_vector
    ranked = sorted(zip(CORPUS_FIXTURE, scores), key=lambda x: -x[1])
    print(f"{'rank':<6}{'citation':<16}{'score':>8}")
    print("-" * 70)
    for i, ((citation, _), score) in enumerate(ranked, 1):
        print(f"{i:<6}{citation:<16}{score:>8.3f}")

    top_citation = ranked[0][0][0]
    print(
        f"\nTop hit: {top_citation}. Retrieval returns PASSAGES, not answers — "
        f"\nnothing is generated, so nothing can be hallucinated. You still read "
        f"\nthe passage and write the rule."
    )
    return 0 if top_citation == "PLACEHOLDER-A" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--retriever", action="store_true", help="also check bge-m3 (~2.2 GB download)"
    )
    args = parser.parse_args()

    cache = os.environ.get("HF_HOME", "<unset — defaults to ~/.cache/huggingface>")
    print(f"HF_HOME: {cache}")
    if "OneDrive" in cache:
        print(
            "WARNING: the weight cache is inside OneDrive and several GB will be "
            "synced. Set HF_HOME somewhere else.",
            file=sys.stderr,
        )

    status = check_gliner()
    if args.retriever:
        status |= check_retriever()
    return status


if __name__ == "__main__":
    raise SystemExit(main())
