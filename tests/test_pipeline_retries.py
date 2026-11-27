"""
Tests for the pipeline's retry counting and failure behaviour. No Groq or database needed:
the SQL generator, retrieval, executor and explainer are replaced with fakes.
"""

import pytest

from backend.agents import pipeline, validator


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    pipeline.clear_cache()
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("ALLOWED_TABLES", raising=False)
    monkeypatch.setattr(pipeline, "get_relevant_tables", lambda q, top_k=4: [{"table": "customers", "columns": ["name"], "score": 0.9}])
    monkeypatch.setattr(pipeline, "execute_query", lambda sql: [{"n": 1}])
    monkeypatch.setattr(pipeline, "explain_result", lambda q, sql, rows: "ok")
    yield
    pipeline.clear_cache()


def script_generator(monkeypatch, outputs):
    """Make the validator's SQL generator return the given SQL strings in order, recording each call."""
    calls = []

    def fake_generate(question, schema_context, feedback=None):
        calls.append(feedback)
        return outputs[len(calls) - 1]

    monkeypatch.setattr(validator, "generate_sql", fake_generate)
    return calls


def test_first_attempt_accepted_means_zero_retries(monkeypatch):
    calls = script_generator(monkeypatch, ["SELECT COUNT(*) FROM customers"])
    out = pipeline.run_pipeline("how many customers?")
    assert out["retries"] == 0
    assert len(calls) == 1


def test_one_rejection_then_success_means_one_retry(monkeypatch):
    calls = script_generator(monkeypatch, ["DROP TABLE customers", "SELECT COUNT(*) FROM customers"])
    out = pipeline.run_pipeline("how many customers?")
    assert out["retries"] == 1
    assert out["sql"] == "SELECT COUNT(*) FROM customers"
    assert "rejected" in calls[1]  # the model was told why


def test_unsafe_query_stops_after_three_generator_calls(monkeypatch):
    calls = script_generator(monkeypatch, ["DROP TABLE customers"] * 6)
    with pytest.raises(validator.UnsafeQueryError):
        pipeline.run_pipeline("delete everything")
    assert len(calls) == 3  # the old fallback made it 6


def test_pipeline_does_not_patch_the_sql_generator(monkeypatch):
    from backend.agents import sql_generator
    before = sql_generator.generate_sql
    script_generator(monkeypatch, ["SELECT 1 FROM customers"])
    pipeline.run_pipeline("x")
    assert sql_generator.generate_sql is before


def test_second_identical_question_is_served_from_cache(monkeypatch):
    calls = script_generator(monkeypatch, ["SELECT COUNT(*) FROM customers"])
    pipeline.run_pipeline("how many customers?")
    again = pipeline.run_pipeline("how many customers?")
    assert again["cached"] is True
    assert len(calls) == 1


def test_pipeline_reports_the_active_agent(monkeypatch):
    script_generator(monkeypatch, ["SELECT COUNT(*) FROM customers"])
    agents = []

    pipeline.run_pipeline("how many customers?", progress_callback=agents.append)

    assert agents == [
        "Schema Retriever",
        "SQL Generator + Validator",
        "Query Executor",
        "Explainer",
    ]
