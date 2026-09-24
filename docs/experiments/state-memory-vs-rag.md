# State Memory vs Retrieval Memory experiment

## Goal

Test the architectural question raised by the UMA-style memory model:

> Should Liv-ay answer "what is the character's current state?" by retrieving past
> facts, or by maintaining an authoritative mutable state and using retrieval only
> for historical/contextual evidence?

This first experiment is deliberately deterministic and has no external API cost.
It does **not** measure Vertex AI embedding quality or Supabase pgvector quality.

## Setup

- Character: `ari`
- Mutable fields: `location`, `emotion`, `relation`, `event_stage`
- 100 seeded state updates (`seed=9147`)
- A current-state query is issued immediately after every update.
- Retrieval baseline:
  - every update is appended as an independent fact,
  - lexical cosine similarity retrieves top 3 facts,
  - no recency/current-state metadata is available.
- CRUD state memory:
  - one authoritative latest value per state key.

The lexical retriever is a cheap surrogate for the architectural failure mode, not
a replacement for the production embedding service.

## Reproducible result

```text
updates=100
retrieval correct=28/100 (28.0%)
CRUD correct=100/100 (100.0%)
retrieval avg context tokens=14.85
CRUD avg context tokens=3.00
```

Retrieval accuracy by key:

| field | correct / queries | accuracy |
|---|---:|---:|
| location | 7 / 24 | 29.2% |
| emotion | 6 / 32 | 18.8% |
| relation | 7 / 22 | 31.8% |
| event_stage | 8 / 22 | 36.4% |

## Interpretation

This experiment does **not** show that RAG is bad at semantic grounding. It shows
that semantic retrieval alone has no contract that says which of several
contradictory, similarly-worded facts is the current truth.

For Liv-ay, the proposed boundary is therefore:

```text
Raw history / original work
        |
        +--> Retrieval memory (RAG)
        |      - scenes
        |      - lore
        |      - prior event evidence
        |
        +--> State updater
               |
               v
        Current State Memory
        - character location
        - emotion / mental / physical state
        - relationships
        - event stage / active events
        - current time / place
```

RAG answers "what past evidence is relevant?".
State memory answers "what is true now?".

## Product implication

The existing `RagService` and embedding pipeline should remain the grounding
layer. The next implementation step should not replace them. Instead, introduce a
separate current-state repository/service with explicit update semantics and feed
its compact snapshot into the story context builder.

## Phase 2: production-stack validation

Repeat the same 100-update dataset using the real Liv-ay stack:

1. Index update facts through the existing Vertex embedding path.
2. Store/search them in Supabase pgvector.
3. Query with `top_k=3` and `top_k=10`.
4. Compare:
   - current-state exact-match accuracy,
   - input/context token count,
   - latency,
   - embedding + retrieval cost.
5. Add a hybrid condition: vector similarity + recency metadata filter/rerank.

Decision rule:
- Keep mutable state outside RAG if CRUD accuracy remains materially higher or
  context cost materially lower.
- Use RAG for history/evidence even if the hybrid retriever closes the accuracy
  gap.

## Run

```bash
python -m experiments.state_memory_vs_rag
pytest -q tests/test_state_memory_experiment.py
```
