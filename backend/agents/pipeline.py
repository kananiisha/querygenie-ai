"""
Full agent pipeline with query result caching and confidence scoring.
"""

from collections.abc import Callable
import time

from backend.schema_indexer.retrieve_schema import get_relevant_tables
from backend.agents.validator import generate_safe_sql_with_retries
from backend.agents.executor import execute_query
from backend.agents.explainer import explain_result

_query_cache: dict = {}
MAX_CACHE_SIZE = 100
SCHEMA_TOP_K = 4  # joins across 3-4 tables need 3-4 tables of context


def calculate_confidence(schema_context: list, sql: str, results: list, retry_count: int = 0) -> dict:
    """
    Calculates a confidence score (0-100) based on:
    - Schema retrieval score from Qdrant (how relevant the tables are)
    - Whether SQL passed validation on first try
    - Whether results are non-empty
    """
    scores = {}

    # 1. Schema retrieval confidence (0-40 points)
    if schema_context:
        avg_score = sum(s.get("score", 0) for s in schema_context) / len(schema_context)
        scores["schema"] = round(min(avg_score * 100, 40))
    else:
        scores["schema"] = 0

    # 2. Validation confidence (0-40 points)
    # Full marks if passed first try, deduct for retries
    scores["validation"] = max(40 - (retry_count * 15), 0)

    # 3. Result confidence (0-20 points)
    if results and len(results) > 0:
        scores["results"] = 20
    else:
        scores["results"] = 5  # empty result still valid, just less confident

    total = sum(scores.values())

    # Confidence label
    if total >= 85:
        label = "High"
        color = "green"
    elif total >= 60:
        label = "Medium"
        color = "orange"
    else:
        label = "Low"
        color = "red"

    return {
        "score": total,
        "label": label,
        "color": color,
        "breakdown": scores,
    }


def run_pipeline(
    question: str,
    table_hint: str | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> dict:
    """
    Runs the full 5-agent pipeline with caching and confidence scoring.
    """
    cache_key = f"{question.strip().lower()}::{table_hint or 'demo'}"
    if cache_key in _query_cache:
        print(f"Cache hit: '{question}'")
        if progress_callback:
            progress_callback("Using cached result")
        cached = _query_cache[cache_key].copy()
        cached["cached"] = True
        return cached

    t_start = time.perf_counter()

    # Step 1: Retrieve schema
    if progress_callback:
        progress_callback("Schema Retriever")
    schema_context = get_relevant_tables(question, top_k=SCHEMA_TOP_K)

    if table_hint:
        hint_in_context = any(s["table"] == table_hint for s in schema_context)
        if not hint_in_context:
            schema_context = [s for s in schema_context if s["table"] != table_hint][:1]
            schema_context.insert(0, {
                "table": table_hint,
                "columns": [],
                "description": f"User uploaded table: {table_hint}",
                "score": 0.8,
            })

    t_retrieved = time.perf_counter()

    # Step 2 + 3: Generate + validate SQL. The validator reports how many retries it needed.
    if progress_callback:
        progress_callback("SQL Generator + Validator")
    sql, retry_count = generate_safe_sql_with_retries(question, schema_context)

    t_generated = time.perf_counter()

    # Step 4: Execute
    if progress_callback:
        progress_callback("Query Executor")
    results = execute_query(sql)
    t_executed = time.perf_counter()

    # Step 5: Explain
    if progress_callback:
        progress_callback("Explainer")
    answer = explain_result(question, sql, results)

    t_explained = time.perf_counter()

    # Step 6: Calculate confidence
    confidence = calculate_confidence(schema_context, sql, results, retry_count)

    output = {
        "question": question,
        "sql": sql,
        "results": results,
        "answer": answer,
        "confidence": confidence,
        "retries": retry_count,
        "timings": {
            "retrieval": round(t_retrieved - t_start, 2),
            "sql_generation": round(t_generated - t_retrieved, 2),
            "execution": round(t_executed - t_generated, 2),
            "explanation": round(t_explained - t_executed, 2),
        },
        "cached": False,
    }

    if len(_query_cache) >= MAX_CACHE_SIZE:
        oldest_key = next(iter(_query_cache))
        del _query_cache[oldest_key]
    _query_cache[cache_key] = output.copy()

    return output


def clear_cache():
    _query_cache.clear()
    print("Query cache cleared.")


if __name__ == "__main__":
    out = run_pipeline("Which customers are from Mumbai?")
    print(f"SQL: {out['sql']}")
    print(f"Answer: {out['answer']}")
    print(f"Confidence: {out['confidence']['score']}% ({out['confidence']['label']})")