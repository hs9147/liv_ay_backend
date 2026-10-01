# Memory research execution plan

## 2026-10-02 sequence update

Proceed without production logs per user instruction. Stage-1 observations remain unverified, but do not block offline stage-2/3 research. The previous baseline prerequisites below apply to production claims/integration, not further offline experiments. See [budget-matched experiment](memory-budget-without-logs.md) for the completed follow-up, results and validation. Live model/provider measurements still require credentials; synthetic results cannot stand in for them.

## Scope and sequence

1. Verify State/RAG/History telemetry and build the operating baseline.
2. Isolate memory availability from reasoning and retrieval quality.
3. Prototype dependency graph memory on the frozen stage-2 dataset.

## Stage 1: telemetry

PR #479 is merged (7fc9ca4b). Production deployment and actual log arrival remain unverified: this environment has neither gcloud nor a connected Cloud Logging tool. Do not substitute synthetic entries for production observations.

Export Cloud Logging entries as a JSON array and run:

```sh
python -m experiments.memory_evaluation --logs exported_logs.json
```

Filter: cloud_run_revision service liv-ay-backend, jsonPayload.contextChars.totalPrompt > 0. Also inspect unstructured next_scene timing entries to detect serialization failures. Verify revision/image against the merged commit before interpreting missing entries.

Collect at least 100 valid turns across 10 sessions, with short/long sessions and RAG-empty/nonempty cases. Record time range, revision, sample count, missing-field count, component medians and prompt p50/p95. These are initial descriptive samples, not a statistical power guarantee. Compare measured prompt total separately: current component metrics use JSON/text representations and are not additive prompt percentages. Future exact attribution must measure rendered sections in ContextBuilder.

Status: analyzer implemented and smoke checked; production collection blocked by unavailable access.

## Stage 2: isolated evaluation

Freeze 20 scenarios, 100 sequential updates each, seeds 0–19. Compare Full History, 5-turn Window, deterministic lossy Summary, State, State+RAG. Query latest facts and historical facts separately, using a separate event-stream oracle. No future records enter online updates; final checkpoints evaluate only available history.

Offline baseline runs with `python -m experiments.memory_evaluation`. This isolates retained information only. Summary here is latest-per-field compaction, not LLM summarization. State+RAG uses oracle ID lookup, not embeddings. Current results must not be labelled production RAG accuracy, character consistency, token cost or MemGym reproduction.

Next live evaluation: same model/prompt/decoding settings and paired scenario seeds; include historical corrections, deletions, contradictory lore, inter-character relations and events. Score current-state errors, historical recall and character consistency separately. Record actual provider token usage and latency. Resample memory subsystem independently while reusing full-system traces where valid; report whole-system-only failures separately.

Status: deterministic storage baseline executed; live reasoning and retrieval evaluation pending stage-1 baseline and credentials.

## Stage 3: dependency graph

Prototype event ID + explicit parent edge + latest state projection. Fetch query evidence and its immediate parent, deduplicate, then order chronologically. Current truth retains precedence. The offline fixture links consecutive updates deliberately; this is a traversal sanity check, not realistic causal extraction or GraMRAG reproduction.

Use stage-2 query set unchanged. Compare against State+RAG under equal context budgets, adding multi-parent dependency, correction, deleted evidence and missing-link cases. Evaluate evidence completeness, stale-reference rate, context size, retrieval calls and latency. Introduce into production only after paired live evaluation shows a useful quality/cost tradeoff. Do not infer a need for graph storage from the toy result.

Status: offline one-hop prototype executed; budget-matched realistic and live tests pending.

## Offline results

| Condition | Latest facts | Past evidence | Dependency evidence | Mean context chars |
|---|---:|---:|---:|---:|
| Full History | 80/80 | 100/100 | 100/100 | 5687.95 |
| Window 5 | 60/80 | 0/100 | 0/100 | 286.30 |
| Summary | 80/80 | 0/100 | 0/100 | 228.00 |
| State | 80/80 | 0/100 | 0/100 | 228.00 |
| State+oracle retrieval | 80/80 | 100/100 | 22/100 | 513.40 |
| Explicit graph traversal | 80/80 | 100/100 | 100/100 | 734.40 |

The graph retrieves additional records; quality gains here are not a budget-matched advantage. Results are deterministic fixture checks, not empirical product-performance estimates.
