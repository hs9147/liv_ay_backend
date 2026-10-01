# Continue memory research without production logs

The user authorized proceeding without operating logs on 2026-10-02. Stage 1 remains unverified; it is no longer a prerequisite for offline stage-2/3 research. Production cost/latency and graph deployment decisions still require empirical validation.

## Experiment

Run `python -m experiments.memory_budget_evaluation`. Twenty seeded synthetic stories each have 100 chronological updates and queries at five checkpoints. Compare authoritative State, State+lexical retrieval, and State+one-hop graph expansion under the same 600/1000/1600-character upper limits. The complete serialized payload, including state and evidence, is budgeted. Current state is reserved first; oversized state raises an explicit error. Gold IDs are used only by the scorer. Retrieval ranks word overlap and recency; no future event enters a checkpoint.

Cases cover two-parent dependencies, location corrections, removed current-state keys with historical evidence retained, and unavailable parent IDs. Deletion here means removal from current state, not privacy erasure of stored evidence. Missing evidence stays unresolved and counts as incomplete.

| Budget (characters) | Lexical complete evidence | Graph complete evidence |
|---|---:|---:|
| 600 | 120/400 | 300/400 |
| 1000 | 180/400 | 300/400 |
| 1600 | 200/400 | 300/400 |

All three conditions preserve current state on 400/400 queries per budget. Graph expansion averages 7.5 edge lookups per query. One hundred queries per condition deliberately require unavailable evidence, so 300/400 is the fixture ceiling. These are paired upper budgets, not identical realized lengths; realized lengths are recorded in the output.

## Validation and limits

`python -m unittest discover -s tests -p 'test_memory_budget_evaluation.py' -v` passes four tests covering all 3,600 rows, budget limits, checkpoint isolation, correction/deletion behavior, missing links and explicit oversized-state failure.

These scenarios are synthetic variations of five repeated chapter patterns. They do not establish semantic retrieval accuracy, story/character quality, confidence intervals, provider token consumption, production latency or billing savings. Links are authored fixture annotations, not inferred causality. No runtime code, database schema or production graph store changes are made.

## Next steps

1. Prepare independent scenarios with contradictory lore, cross-character events and longer causal chains.
2. Run the same checkpoint/query set with the actual model and vector retrieval when credentials are available, recording provider usage separately.
3. Decide on graph integration only after paired quality/cost evaluation; keep current-state precedence.

Operational telemetry remains useful but does not block this research sequence.
