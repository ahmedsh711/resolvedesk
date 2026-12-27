"""Unit and Postgres integration tests for LangGraph checkpoint persistence."""

import json
import os
import subprocess  # noqa: S404
import sys
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from langgraph.graph import END, START, StateGraph
from resolvedesk_bank.checkpoints import (
    MAX_THREAD_ID_LENGTH,
    generate_thread_id,
    normalize_postgres_conninfo,
    open_postgres_checkpointer,
    prune_old_checkpoints,
    validate_thread_id,
)
from resolvedesk_core.decisions import ChecklistItem
from resolvedesk_core.state import CaseState, new_case_state
from sqlalchemy.engine import make_url
from testcontainers.community.postgres import PostgresContainer

_GRAPH_BUILDER_SRC = """
from langgraph.graph import END, START, StateGraph
from resolvedesk_core.decisions import ChecklistItem
from resolvedesk_core.state import CaseState

def step_one(state: CaseState) -> dict[str, object]:
    item = ChecklistItem(id="verify_id", description="Confirm customer identity", status="done")
    return {
        "checklist": [*state.checklist, item],
        "known_facts": {**state.known_facts, "account_tier": "premium"},
        "evidence_ids": [*state.evidence_ids, "doc_dispute::c0"],
        "steps_used": state.steps_used + 1,
    }

def step_two(state: CaseState) -> dict[str, object]:
    assert state.steps_used == 1, f"expected steps_used=1, got {state.steps_used}"
    assert state.known_facts.get("account_tier") == "premium"
    assert state.evidence_ids == ["doc_dispute::c0"]
    assert len(state.checklist) == 1 and state.checklist[0].id == "verify_id"
    return {"steps_used": state.steps_used + 1, "done": True}

def build_graph(checkpointer):
    builder = StateGraph(CaseState)
    builder.add_node("step_one", step_one)
    builder.add_node("step_two", step_two)
    builder.add_edge(START, "step_one")
    builder.add_edge("step_one", "step_two")
    builder.add_edge("step_two", END)
    return builder.compile(checkpointer=checkpointer, interrupt_before=["step_two"])
"""

_SUBPROCESS_STEP1_SRC = (
    _GRAPH_BUILDER_SRC
    + """
import os
from resolvedesk_bank.checkpoints import open_postgres_checkpointer
from resolvedesk_core.state import new_case_state

database_url = os.environ["DATABASE_URL"]
thread_id = os.environ["THREAD_ID"]
config = {"configurable": {"thread_id": thread_id}}

with open_postgres_checkpointer(database_url, setup=True) as checkpointer:
    graph = build_graph(checkpointer)
    initial = new_case_state(case_id="case-crash-test", thread_id=thread_id)
    graph.invoke(initial, config)

print("CHECKPOINTED", flush=True)
os._exit(137)
"""
)

_SUBPROCESS_STEP2_SRC = (
    _GRAPH_BUILDER_SRC
    + """
import json
import os
from resolvedesk_bank.checkpoints import open_postgres_checkpointer

database_url = os.environ["DATABASE_URL"]
thread_id = os.environ["THREAD_ID"]
config = {"configurable": {"thread_id": thread_id}}

with open_postgres_checkpointer(database_url, setup=False) as checkpointer:
    graph = build_graph(checkpointer)
    snapshot = graph.get_state(config)
    values = snapshot.values
    checklist = values["checklist"]
    recovered = {
        "steps_used": values["steps_used"],
        "known_facts": values["known_facts"],
        "evidence_ids": values["evidence_ids"],
        "checklist_ids": [item.id for item in checklist],
        "checklist_statuses": [item.status for item in checklist],
    }
    assert recovered["steps_used"] == 1, recovered
    assert recovered["known_facts"] == {"account_tier": "premium"}, recovered
    assert recovered["evidence_ids"] == ["doc_dispute::c0"], recovered
    assert recovered["checklist_ids"] == ["verify_id"], recovered
    assert recovered["checklist_statuses"] == ["done"], recovered

    final = graph.invoke(None, config)
    result = {
        "recovered": recovered,
        "final_steps_used": final["steps_used"],
        "final_done": final["done"],
    }

print(json.dumps(result), flush=True)
"""
)


def _step_one(state: CaseState) -> dict[str, object]:
    item = ChecklistItem(id="verify_id", description="Confirm customer identity", status="done")
    return {
        "checklist": [*state.checklist, item],
        "known_facts": {**state.known_facts, "account_tier": "premium"},
        "evidence_ids": [*state.evidence_ids, "doc_dispute::c0"],
        "steps_used": state.steps_used + 1,
    }


def _count_rows(conninfo: str, table: str, thread_id: str) -> int:
    with psycopg.connect(conninfo) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT COUNT(*) FROM {table} WHERE thread_id = %s",  # noqa: S608
            (thread_id,),
        )
        row = cur.fetchone()
        assert row is not None
        return int(row[0])


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with PostgresContainer("pgvector/pgvector:1.0.0-pg17") as container:
        raw_url = container.get_connection_url()
        psycopg_url = (
            make_url(raw_url)
            .set(drivername="postgresql+psycopg")
            .render_as_string(hide_password=False)
        )
        yield psycopg_url


def test_validate_thread_id_accepts_valid_values() -> None:
    tid = generate_thread_id()
    assert validate_thread_id(tid) == tid
    boundary = "a" * MAX_THREAD_ID_LENGTH
    assert validate_thread_id(boundary) == boundary


@pytest.mark.parametrize("bad_id", ["", "   ", "\t\n", "x" * (MAX_THREAD_ID_LENGTH + 1)])
def test_validate_thread_id_rejects_invalid_values(bad_id: str) -> None:
    with pytest.raises(ValueError):
        validate_thread_id(bad_id)


def test_generate_thread_id_returns_unique_uuid4() -> None:
    first = generate_thread_id()
    second = generate_thread_id()
    assert first != second
    assert uuid.UUID(first).version == 4
    assert uuid.UUID(second).version == 4


def test_normalize_postgres_conninfo() -> None:
    assert (
        normalize_postgres_conninfo("postgresql+psycopg://user:pw@localhost:5432/bank")
        == "postgresql://user:pw@localhost:5432/bank"
    )
    assert (
        normalize_postgres_conninfo("postgresql+psycopg2://user:pw@localhost:5432/bank")
        == "postgresql://user:pw@localhost:5432/bank"
    )
    assert (
        normalize_postgres_conninfo("postgresql://user:pw@localhost:5432/bank")
        == "postgresql://user:pw@localhost:5432/bank"
    )
    assert (
        normalize_postgres_conninfo("  POSTGRESQL+PSYCOPG://user:pw@host/db  ")
        == "postgresql://user:pw@host/db"
    )
    with pytest.raises(ValueError):
        normalize_postgres_conninfo("")
    with pytest.raises(ValueError):
        normalize_postgres_conninfo("   ")


def test_prune_old_checkpoints_empty_returns_zero() -> None:
    assert prune_old_checkpoints("", thread_ids=[]) == 0


@pytest.mark.postgres
def test_killed_process_recovers_case_state_from_postgres(postgres_url: str) -> None:
    thread_id = generate_thread_id()
    env = {**os.environ, "DATABASE_URL": postgres_url, "THREAD_ID": thread_id}

    proc1 = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _SUBPROCESS_STEP1_SRC],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc1.returncode == 137, f"stdout={proc1.stdout!r} stderr={proc1.stderr!r}"
    assert "CHECKPOINTED" in proc1.stdout

    proc2 = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _SUBPROCESS_STEP2_SRC],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc2.returncode == 0, f"stdout={proc2.stdout!r} stderr={proc2.stderr!r}"
    payload = json.loads(proc2.stdout.strip().splitlines()[-1])
    assert payload["recovered"] == {
        "steps_used": 1,
        "known_facts": {"account_tier": "premium"},
        "evidence_ids": ["doc_dispute::c0"],
        "checklist_ids": ["verify_id"],
        "checklist_statuses": ["done"],
    }
    assert payload["final_steps_used"] == 2
    assert payload["final_done"] is True


@pytest.mark.postgres
def test_prune_old_checkpoints_deletes_only_requested_thread(postgres_url: str) -> None:
    conninfo = normalize_postgres_conninfo(postgres_url)
    thread_drop = generate_thread_id()
    thread_keep = generate_thread_id()

    with open_postgres_checkpointer(postgres_url, setup=True) as checkpointer:
        builder = StateGraph(CaseState)
        builder.add_node("step_one", _step_one)
        builder.add_edge(START, "step_one")
        builder.add_edge("step_one", END)
        graph = builder.compile(checkpointer=checkpointer)

        graph.invoke(
            new_case_state(case_id="case-drop", thread_id=thread_drop),
            {"configurable": {"thread_id": thread_drop}},
        )
        graph.invoke(
            new_case_state(case_id="case-keep", thread_id=thread_keep),
            {"configurable": {"thread_id": thread_keep}},
        )

    assert _count_rows(conninfo, "checkpoints", thread_drop) >= 1
    assert _count_rows(conninfo, "checkpoints", thread_keep) >= 1

    with pytest.raises(ValueError):
        prune_old_checkpoints(postgres_url, thread_ids=[thread_keep, "   "])
    assert _count_rows(conninfo, "checkpoints", thread_keep) >= 1

    deleted = prune_old_checkpoints(postgres_url, thread_ids=[thread_drop])
    assert deleted >= 1

    for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
        assert _count_rows(conninfo, table, thread_drop) == 0

    assert _count_rows(conninfo, "checkpoints", thread_keep) >= 1
    with open_postgres_checkpointer(postgres_url, setup=False) as checkpointer:
        builder = StateGraph(CaseState)
        builder.add_node("step_one", _step_one)
        builder.add_edge(START, "step_one")
        builder.add_edge("step_one", END)
        graph = builder.compile(checkpointer=checkpointer)
        kept_state = graph.get_state({"configurable": {"thread_id": thread_keep}})
        assert kept_state.values["case_id"] == "case-keep"
        assert kept_state.values["steps_used"] == 1
