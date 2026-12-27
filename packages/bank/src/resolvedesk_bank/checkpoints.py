"""Postgres checkpoint management helpers for LangGraph agent state."""

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver

MAX_THREAD_ID_LENGTH = 255


def validate_thread_id(thread_id: str) -> str:
    """Validate a checkpoint thread ID and return it unchanged."""
    if not isinstance(thread_id, str):
        raise ValueError("thread_id must be a string")
    if not thread_id or not thread_id.strip():
        raise ValueError("thread_id must not be empty or whitespace-only")
    if len(thread_id) > MAX_THREAD_ID_LENGTH:
        raise ValueError(
            f"thread_id length {len(thread_id)} exceeds maximum of {MAX_THREAD_ID_LENGTH}"
        )
    return thread_id


def generate_thread_id() -> str:
    """Generate a new UUID4 thread identifier."""
    return str(uuid.uuid4())


def normalize_postgres_conninfo(database_url: str) -> str:
    """Convert SQLAlchemy psycopg URL schemes to a plain postgresql:// URI."""
    cleaned = database_url.strip()
    if not cleaned:
        raise ValueError("database_url must not be empty")
    lower = cleaned.lower()
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://"):
        if lower.startswith(prefix):
            return "postgresql://" + cleaned[len(prefix) :]
    return cleaned


@contextmanager
def open_postgres_checkpointer(
    database_url: str, *, setup: bool = True
) -> Iterator[PostgresSaver]:
    """Open a PostgresSaver checkpointer and optionally run table setup."""
    conninfo = normalize_postgres_conninfo(database_url)
    with PostgresSaver.from_conn_string(conninfo) as saver:
        if setup:
            saver.setup()
        yield saver


def prune_old_checkpoints(database_url: str, *, thread_ids: Sequence[str]) -> int:
    """Delete checkpoint rows for the given thread IDs in one transaction."""
    if not thread_ids:
        return 0
    validated = [validate_thread_id(thread_id) for thread_id in thread_ids]
    conninfo = normalize_postgres_conninfo(database_url)
    with psycopg.connect(conninfo) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM checkpoint_writes WHERE thread_id = ANY(%s)", (validated,))
        cur.execute("DELETE FROM checkpoint_blobs WHERE thread_id = ANY(%s)", (validated,))
        cur.execute("DELETE FROM checkpoints WHERE thread_id = ANY(%s)", (validated,))
        deleted_checkpoints = cur.rowcount
    return deleted_checkpoints
