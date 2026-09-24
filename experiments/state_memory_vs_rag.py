"""Deterministic experiment: append-only retrieval memory vs CRUD current-state memory.

This is an architecture experiment, not a benchmark of Vertex AI or pgvector.
The retrieval baseline intentionally models a common failure mode: state updates are
stored as independent facts and retrieved by semantic similarity without an
explicit current-state contract.

Run:
    python -m experiments.state_memory_vs_rag
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import sqrt
import random
import re


SEED = 9147
UPDATE_COUNT = 100
TOP_K = 3
CHARACTER = "ari"

STATE_VALUES: dict[str, list[str]] = {
    "location": ["station", "rooftop", "cafe", "library", "alley"],
    "emotion": ["calm", "joyful", "angry", "sad", "afraid"],
    "relation": ["distrust", "neutral", "friendly", "trusted", "hostile"],
    "event_stage": ["intro", "development", "crisis", "climax", "ending"],
}


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_]+", text.lower())


def _cosine(a: Counter[str], b: Counter[str]) -> float:
    common = set(a) & set(b)
    numerator = sum(a[key] * b[key] for key in common)
    norm_a = sqrt(sum(value * value for value in a.values()))
    norm_b = sqrt(sum(value * value for value in b.values()))
    return numerator / (norm_a * norm_b) if norm_a and norm_b else 0.0


@dataclass(frozen=True)
class Fact:
    seq: int
    key: str
    value: str
    text: str


@dataclass(frozen=True)
class QueryResult:
    value: str | None
    context_tokens: int


@dataclass(frozen=True)
class ExperimentResult:
    updates: int
    rag_correct: int
    crud_correct: int
    rag_accuracy: float
    crud_accuracy: float
    rag_avg_context_tokens: float
    crud_avg_context_tokens: float
    rag_accuracy_by_key: dict[str, float]


class RetrievalMemory:
    """Append-only facts retrieved only by lexical cosine similarity.

    Ties are intentionally stable toward older facts. This exposes stale-state
    risk when many updates about the same state field are semantically alike.
    """

    def __init__(self, top_k: int = TOP_K) -> None:
        self.top_k = top_k
        self.facts: list[Fact] = []

    def update(self, seq: int, key: str, value: str) -> None:
        self.facts.append(
            Fact(
                seq=seq,
                key=key,
                value=value,
                text=f"character {CHARACTER} {key} is {value}",
            )
        )

    def query(self, key: str) -> QueryResult:
        query_vector = Counter(_tokens(f"what is character {CHARACTER} current {key}"))
        scored: list[tuple[float, Fact]] = []
        for fact in self.facts:
            fact_vector = Counter(_tokens(fact.text))
            scored.append((_cosine(query_vector, fact_vector), fact))

        scored.sort(key=lambda item: (-item[0], item[1].seq))
        top = [fact for _, fact in scored[: self.top_k]]
        matching = [fact for fact in top if fact.key == key]
        value = max(matching, key=lambda fact: fact.seq).value if matching else None
        tokens = sum(len(_tokens(fact.text)) for fact in top)
        return QueryResult(value=value, context_tokens=tokens)


class CrudStateMemory:
    """Authoritative current-state store: one latest value per state key."""

    def __init__(self) -> None:
        self.state: dict[str, str] = {}

    def update(self, seq: int, key: str, value: str) -> None:
        del seq
        self.state[key] = value

    def query(self, key: str) -> QueryResult:
        value = self.state.get(key)
        tokens = len(_tokens(f"{CHARACTER} {key} {value}")) if value is not None else 0
        return QueryResult(value=value, context_tokens=tokens)


def run_experiment(seed: int = SEED, updates: int = UPDATE_COUNT) -> ExperimentResult:
    rng = random.Random(seed)
    rag = RetrievalMemory()
    crud = CrudStateMemory()
    truth: dict[str, str] = {}

    rag_correct = 0
    crud_correct = 0
    rag_tokens: list[int] = []
    crud_tokens: list[int] = []
    per_key_correct: dict[str, int] = defaultdict(int)
    per_key_total: dict[str, int] = defaultdict(int)

    keys = list(STATE_VALUES)
    for seq in range(1, updates + 1):
        key = rng.choice(keys)
        value = rng.choice(STATE_VALUES[key])
        truth[key] = value

        rag.update(seq, key, value)
        crud.update(seq, key, value)

        rag_result = rag.query(key)
        crud_result = crud.query(key)

        rag_ok = rag_result.value == truth[key]
        crud_ok = crud_result.value == truth[key]

        rag_correct += int(rag_ok)
        crud_correct += int(crud_ok)
        per_key_correct[key] += int(rag_ok)
        per_key_total[key] += 1
        rag_tokens.append(rag_result.context_tokens)
        crud_tokens.append(crud_result.context_tokens)

    return ExperimentResult(
        updates=updates,
        rag_correct=rag_correct,
        crud_correct=crud_correct,
        rag_accuracy=rag_correct / updates,
        crud_accuracy=crud_correct / updates,
        rag_avg_context_tokens=sum(rag_tokens) / len(rag_tokens),
        crud_avg_context_tokens=sum(crud_tokens) / len(crud_tokens),
        rag_accuracy_by_key={
            key: per_key_correct[key] / per_key_total[key]
            for key in keys
            if per_key_total[key]
        },
    )


def main() -> None:
    result = run_experiment()
    print("state-memory experiment")
    print(f"updates={result.updates} seed={SEED} top_k={TOP_K}")
    print(
        "retrieval: "
        f"{result.rag_correct}/{result.updates} "
        f"({result.rag_accuracy:.1%}), "
        f"avg_context_tokens={result.rag_avg_context_tokens:.2f}"
    )
    print(
        "crud: "
        f"{result.crud_correct}/{result.updates} "
        f"({result.crud_accuracy:.1%}), "
        f"avg_context_tokens={result.crud_avg_context_tokens:.2f}"
    )
    print("retrieval_accuracy_by_key:")
    for key, accuracy in result.rag_accuracy_by_key.items():
        print(f"  {key}: {accuracy:.1%}")


if __name__ == "__main__":
    main()
