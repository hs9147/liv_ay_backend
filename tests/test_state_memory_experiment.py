from experiments.state_memory_vs_rag import (
    CrudStateMemory,
    RetrievalMemory,
    run_experiment,
)


def test_crud_memory_returns_latest_value():
    memory = CrudStateMemory()
    memory.update(1, "location", "station")
    memory.update(2, "location", "library")

    assert memory.query("location").value == "library"


def test_retrieval_baseline_can_return_stale_value():
    memory = RetrievalMemory(top_k=3)
    memory.update(1, "location", "station")
    memory.update(2, "location", "cafe")
    memory.update(3, "location", "rooftop")
    memory.update(4, "location", "library")

    assert memory.query("location").value == "rooftop"


def test_experiment_is_reproducible():
    result = run_experiment(seed=9147, updates=100)

    assert result.rag_correct == 28
    assert result.crud_correct == 100
    assert result.rag_accuracy == 0.28
    assert result.crud_accuracy == 1.0
    assert result.rag_avg_context_tokens == 14.85
    assert result.crud_avg_context_tokens == 3.0
