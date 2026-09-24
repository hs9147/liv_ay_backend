# Authoritative State Memory boundary

## Decision

Mutable game truth and retrieval evidence are separate responsibilities.

- **State Memory**: current time/place, character mutable state, relationships,
  event stages and active/possible/finished event sets.
- **RAG / history**: original scene text, lore and prior evidence that may help
  generate the next scene.

If retrieved evidence or conversation history conflicts with State Memory, the
State Memory snapshot wins.

## Implementation

The persisted Layer2 schema is intentionally unchanged in this step.
`StateMemory.snapshot(layer2_state)` creates a detached projection and
`ContextBuilder` receives it as a separate input from `scene_chunks`.

This gives us an architectural boundary without a Firestore migration. A later
change can move the authoritative store behind the same boundary (Firestore,
Redis, SQL, etc.) without changing prompt semantics.

## Prompt contract

```text
[Scene source text]                <- RAG evidence
[Conversation history]             <- historical evidence
[Authoritative current state]      <- current truth
```

Conflict rule: authoritative current state wins.

## Follow-up

1. Measure prompt token change before/after the boundary.
2. Add state version / optimistic concurrency if concurrent multiplayer writes
   become a problem.
3. Consider storing state snapshots or deltas independently only when operational
   requirements justify a persistence migration.
