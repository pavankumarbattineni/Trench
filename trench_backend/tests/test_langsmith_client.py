"""LangSmith reads go through the v2 run search and come back in the old shape."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS
from uuid import uuid4

import httpx
from langsmith import _exceptions as v2
from langsmith.utils import (
    LangSmithAuthError,
    LangSmithConnectionError,
    LangSmithNotFoundError,
    LangSmithRateLimitError,
)

from app.utils import langsmith_client as ls


def test_queries_are_scoped_to_the_project_and_fetch_only_what_they_need(monkeypatch):
    seen = []

    class Runs:
        def query_v2(self, **query):
            seen.append(query)
            return iter([])

    class Api:
        runs = Runs()

    monkeypatch.setattr(ls, "_project_id", lambda: "p1")
    monkeypatch.setattr(ls, "_api", lambda: Api())
    ls.list_user_root_runs("u", datetime.now(UTC))
    ls.fetch_trace_runs("t")
    assert all(q["project_ids"] == ["p1"] and q["include_subtree_usage"] for q in seen)
    assert "INPUTS" not in seen[0]["selects"] and seen[0]["is_root"]
    assert 'eq(metadata_value, "u")' in seen[0]["filter"]
    assert {"INPUTS", "OUTPUTS", "PARENT_RUN_IDS", "TOTAL_COST"} <= set(
        seen[1]["selects"]
    )
    assert seen[1]["trace_id"] == "t"
    assert (datetime.now(UTC) - seen[1]["min_start_time"]).days in (399, 400)


def test_missing_project_reads_as_no_runs(monkeypatch):
    class Missing:
        def read_project(self, **_):
            raise LangSmithNotFoundError("Project trench not found")

    ls._project_id.cache_clear()
    monkeypatch.setattr(ls, "_client", lambda: Missing())
    assert ls.list_user_root_runs("u", datetime.now(UTC)) == []
    assert ls.fetch_trace_runs("t") == []
    ls._project_id.cache_clear()


def test_v2_runs_read_as_the_old_run_shape():
    root_id = uuid4()
    child = NS(
        id=uuid4(),
        trace_id=root_id,
        name="ChatOpenAI",
        run_type="LLM",
        status="SUCCESS",
        start_time=datetime.now(UTC),
        end_time=None,
        parent_run_ids=[root_id],
        extra={},
        metadata={"user_id": "u1"},
        inputs=None,
        outputs={"x": 1},
        tags=["a"],
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        total_cost=0.01,
    )
    run = ls._to_run(child)
    assert (run.run_type, run.status, run.parent_run_id) == ("llm", "success", root_id)
    assert run.extra["metadata"]["user_id"] == "u1"
    assert run.inputs == {} and run.total_tokens == 15


def test_v2_errors_read_as_the_old_errors():
    request = httpx.Request("POST", "https://x/v2/runs/query")

    def status(cls, code):
        return cls("e", response=httpx.Response(code, request=request), body=None)

    assert isinstance(
        ls._as_old_error(status(v2.AuthenticationError, 401)), LangSmithAuthError
    )
    assert isinstance(
        ls._as_old_error(status(v2.RateLimitError, 429)), LangSmithRateLimitError
    )
    assert isinstance(
        ls._as_old_error(v2.APIConnectionError(request=request)),
        LangSmithConnectionError,
    )
