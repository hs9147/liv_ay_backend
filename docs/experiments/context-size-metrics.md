# Context size metrics

The active single-turn generation path now emits prompt composition metrics in
the existing `next_scene timing` structured log.

## Fields

```text
contextChars.state
contextChars.rag
contextChars.history
contextChars.systemPrompt
contextChars.userMessage
contextChars.totalPrompt

contextEstimatedTokens.*
contextMeta.historyTurns
contextMeta.ragChunks
contextMeta.stateCharacters
contextMeta.activeEvents
contextMeta.possibleEvents
```

`contextChars` is the canonical measurement.

`contextEstimatedTokens` is deliberately labelled as an estimate and uses
`ceil(chars / 4)`. It is intended for trend comparison and optimization
experiments, not billing reconciliation.

## Initial analysis questions

1. What percentage of total prompt size is State Memory vs RAG vs history?
2. Does State Memory grow with session length, or stay approximately bounded?
3. At what turn count does conversation history become more expensive than RAG?
4. Does `history_reference_need` increase quality enough to justify 6-10 turn windows?
5. Can inactive relationship/state fields be selectively projected without
   reducing story consistency?

No extra model or tokenizer call is made, so the metrics add only local
serialization/counting overhead.
