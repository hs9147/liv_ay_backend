"""Phase 2: real Vertex embedding + Supabase pgvector validation.

Uses the existing production-compatible scene_embeddings table with an isolated
experiment content_id, then cleans up all experiment rows.

Run from an environment with normal Liv-ay Vertex/Supabase credentials:
    python -m experiments.state_memory_vs_rag_live

This script never modifies schema and never touches non-experiment content_ids.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import time
import uuid

from app.core.supabase_client import get_supabase
from app.shared.embedding_service import generate_embeddings, generate_embedding
from experiments.state_memory_vs_rag import (
    CHARACTER,
    SEED,
    STATE_VALUES,
    CrudStateMemory,
)
import random


@dataclass(frozen=True)
class LiveFact:
    seq: int
    key: str
    value: str

    @property
    def scene_id(self) -> str:
        return f"state-{self.seq:03d}-{self.key}-{self.value}"

    @property
    def text(self) -> str:
        return f"character {CHARACTER} {self.key} is {self.value}"


@dataclass
class StrategyStats:
    correct: int = 0
    queries: int = 0
    context_tokens: int = 0
    latency_ms: float = 0.0

    @property
    def accuracy(self) -> float:
        return self.correct / self.queries if self.queries else 0.0

    @property
    def avg_latency_ms(self) -> float:
        return self.latency_ms / self.queries if self.queries else 0.0

    @property
    def avg_context_tokens(self) -> float:
        return self.context_tokens / self.queries if self.queries else 0.0


def _token_estimate(text: str) -> int:
    # Same cheap surrogate for all strategies; provider token usage is not exposed
    # by the embedding endpoint used in this repository.
    return max(1, len(text.split()))


def _parse_scene_id(scene_id: str) -> tuple[int, str, str]:
    # state-001-location-library
    _, seq, key, *value_parts = scene_id.split("-")
    return int(seq), key, "-".join(value_parts)


def _pick_latest_for_key(rows: list[dict], key: str) -> tuple[str | None, int]:
    candidates: list[tuple[int, str, str]] = []
    tokens = 0
    for row in rows:
        scene_id = row.get("scene_id") or ""
        try:
            seq, row_key, value = _parse_scene_id(scene_id)
        except (TypeError, ValueError):
            continue
        text = row.get("text") or f"character {CHARACTER} {row_key} is {value}"
        tokens += _token_estimate(text)
        if row_key == key:
            candidates.append((seq, row_key, value))
    if not candidates:
        return None, tokens
    return max(candidates, key=lambda item: item[0])[2], tokens


async def _search(sb, content_id: str, query: str, top_k: int) -> tuple[list[dict], float]:
    embedding = await generate_embedding(query)
    if not embedding or not any(embedding):
        raise RuntimeError("Vertex embedding returned empty/zero vector")

    started = time.perf_counter()
    response = sb.rpc(
        "match_scene_embeddings",
        {
            "query_embedding": embedding,
            "match_count": top_k,
            "filter_content_id": content_id,
        },
    ).execute()
    latency_ms = (time.perf_counter() - started) * 1000
    return response.data or [], latency_ms


async def run_live_experiment(updates: int = 100, seed: int = SEED) -> dict:
    sb = get_supabase()
    if not sb:
        raise RuntimeError("Supabase is not configured")

    rng = random.Random(seed)
    keys = list(STATE_VALUES)
    facts: list[LiveFact] = []
    truth: dict[str, str] = {}
    for seq in range(1, updates + 1):
        key = rng.choice(keys)
        value = rng.choice(STATE_VALUES[key])
        facts.append(LiveFact(seq=seq, key=key, value=value))
        truth[key] = value

    content_id = f"__state_memory_exp__{uuid.uuid4().hex}"
    texts = [fact.text for fact in facts]

    embed_started = time.perf_counter()
    embeddings = await generate_embeddings(texts)
    embedding_ms = (time.perf_counter() - embed_started) * 1000
    if len(embeddings) != len(facts) or any(not emb or not any(emb) for emb in embeddings):
        raise RuntimeError("Failed to generate all Vertex embeddings")

    rows = [
        {
            "content_id": content_id,
            "scene_id": fact.scene_id,
            "event_id": fact.key,
            "event_stage": float(fact.seq),
            "text": fact.text,
            "embedding": embedding,
        }
        for fact, embedding in zip(facts, embeddings)
    ]

    # Use the existing table directly because the shared VectorStore intentionally
    # exposes only the production scene_id/embedding subset.
    sb.table("scene_embeddings").upsert(
        rows, on_conflict="content_id,scene_id"
    ).execute()

    strategies = {
        "vector_top3": StrategyStats(),
        "vector_top10": StrategyStats(),
        "vector_top10_recency": StrategyStats(),
        "crud": StrategyStats(),
    }
    crud = CrudStateMemory()

    try:
        current_truth: dict[str, str] = {}
        # Replay the same 100 updates. The vector corpus contains all facts, matching
        # the common append-only-memory design whose stale-state risk we are testing.
        for fact in facts:
            current_truth[fact.key] = fact.value
            crud.update(fact.seq, fact.key, fact.value)
            query = f"what is character {CHARACTER} current {fact.key}"

            for name, top_k in (("vector_top3", 3), ("vector_top10", 10)):
                rows_found, latency = await _search(sb, content_id, query, top_k)
                value, tokens = _pick_latest_for_key(rows_found, fact.key)
                stat = strategies[name]
                stat.queries += 1
                stat.correct += int(value == current_truth[fact.key])
                stat.context_tokens += tokens
                stat.latency_ms += latency

            rows_found, latency = await _search(sb, content_id, query, 10)
            # Recency rerank: similarity performs candidate generation, explicit
            # sequence metadata decides current truth among same-key candidates.
            value, tokens = _pick_latest_for_key(rows_found, fact.key)
            stat = strategies["vector_top10_recency"]
            stat.queries += 1
            stat.correct += int(value == current_truth[fact.key])
            stat.context_tokens += tokens
            stat.latency_ms += latency

            started = time.perf_counter()
            crud_result = crud.query(fact.key)
            crud_latency = (time.perf_counter() - started) * 1000
            stat = strategies["crud"]
            stat.queries += 1
            stat.correct += int(crud_result.value == current_truth[fact.key])
            stat.context_tokens += crud_result.context_tokens
            stat.latency_ms += crud_latency
    finally:
        sb.table("scene_embeddings").delete().eq("content_id", content_id).execute()

    return {
        "updates": updates,
        "seed": seed,
        "embedding_batch_ms": round(embedding_ms, 2),
        "strategies": {
            name: {
                "correct": stat.correct,
                "queries": stat.queries,
                "accuracy": round(stat.accuracy, 4),
                "avg_context_tokens": round(stat.avg_context_tokens, 2),
                "avg_retrieval_latency_ms": round(stat.avg_latency_ms, 2),
            }
            for name, stat in strategies.items()
        },
    }


async def main() -> None:
    result = await run_live_experiment()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
