"""Phase 2: real Vertex embedding + Supabase pgvector validation.

Uses the existing scene_embeddings table with an isolated experiment content_id.
Rows are inserted incrementally so no query can see future state. All experiment
rows are removed in a finally block.

Run in a normal Liv-ay environment:
    python -m experiments.state_memory_vs_rag_live
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import random
import time
import uuid

from app.core.supabase_client import get_supabase
from app.shared.embedding_service import generate_embedding
from experiments.state_memory_vs_rag import (
    CHARACTER,
    SEED,
    STATE_VALUES,
    CrudStateMemory,
)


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
    return max(1, len(text.split()))


def _parse_scene_id(scene_id: str) -> tuple[int, str, str]:
    _, seq, key, *value_parts = scene_id.split("-")
    return int(seq), key, "-".join(value_parts)


def _rows_with_tokens(rows: list[dict]) -> tuple[list[tuple[int, str, str]], int]:
    parsed: list[tuple[int, str, str]] = []
    tokens = 0
    for row in rows:
        scene_id = row.get("scene_id") or ""
        try:
            seq, key, value = _parse_scene_id(scene_id)
        except (TypeError, ValueError):
            continue
        text = row.get("text") or f"character {CHARACTER} {key} is {value}"
        tokens += _token_estimate(text)
        parsed.append((seq, key, value))
    return parsed, tokens


def _pick_vector_order_for_key(rows: list[dict], key: str) -> tuple[str | None, int]:
    """Use pgvector ranking exactly as returned; no recency knowledge."""
    parsed, tokens = _rows_with_tokens(rows)
    for _, row_key, value in parsed:
        if row_key == key:
            return value, tokens
    return None, tokens


def _pick_latest_for_key(rows: list[dict], key: str) -> tuple[str | None, int]:
    """Hybrid strategy: semantic candidate generation + explicit recency rerank."""
    parsed, tokens = _rows_with_tokens(rows)
    matching = [item for item in parsed if item[1] == key]
    if not matching:
        return None, tokens
    return max(matching, key=lambda item: item[0])[2], tokens


def _rpc_search(sb, content_id: str, query_embedding: list[float], top_k: int) -> tuple[list[dict], float]:
    started = time.perf_counter()
    response = sb.rpc(
        "match_scene_embeddings",
        {
            "query_embedding": query_embedding,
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
    for seq in range(1, updates + 1):
        key = rng.choice(keys)
        value = rng.choice(STATE_VALUES[key])
        facts.append(LiveFact(seq=seq, key=key, value=value))

    content_id = f"__state_memory_exp__{uuid.uuid4().hex}"
    strategies = {
        "vector_top3": StrategyStats(),
        "vector_top10": StrategyStats(),
        "vector_top10_recency": StrategyStats(),
        "crud": StrategyStats(),
    }
    crud = CrudStateMemory()
    embedding_ms = 0.0
    current_truth: dict[str, str] = {}

    try:
        for fact in facts:
            current_truth[fact.key] = fact.value
            crud.update(fact.seq, fact.key, fact.value)

            started = time.perf_counter()
            fact_embedding = await generate_embedding(fact.text)
            embedding_ms += (time.perf_counter() - started) * 1000
            if not fact_embedding or not any(fact_embedding):
                raise RuntimeError(f"Vertex embedding failed for seq={fact.seq}")

            sb.table("scene_embeddings").upsert(
                [{
                    "content_id": content_id,
                    "scene_id": fact.scene_id,
                    "event_id": fact.key,
                    "event_stage": float(fact.seq),
                    "text": fact.text,
                    "embedding": fact_embedding,
                }],
                on_conflict="content_id,scene_id",
            ).execute()

            query = f"what is character {CHARACTER} current {fact.key}"
            started = time.perf_counter()
            query_embedding = await generate_embedding(query)
            embedding_ms += (time.perf_counter() - started) * 1000
            if not query_embedding or not any(query_embedding):
                raise RuntimeError(f"Vertex query embedding failed for seq={fact.seq}")

            for name, top_k in (("vector_top3", 3), ("vector_top10", 10)):
                rows_found, latency = _rpc_search(sb, content_id, query_embedding, top_k)
                value, tokens = _pick_vector_order_for_key(rows_found, fact.key)
                stat = strategies[name]
                stat.queries += 1
                stat.correct += int(value == current_truth[fact.key])
                stat.context_tokens += tokens
                stat.latency_ms += latency

            rows_found, latency = _rpc_search(sb, content_id, query_embedding, 10)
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
        "embedding_total_ms": round(embedding_ms, 2),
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
    print(json.dumps(await run_live_experiment(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
