"""Idempotent ingestion pipeline for policy documents and chunks."""

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from resolvedesk_core.ports import TextEmbedder
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from resolvedesk_bank.models import utcnow
from resolvedesk_bank.policy_models import PolicyChunk, PolicyDocument

ChunkStrategy = Literal["whole_doc", "split"]


@dataclass(frozen=True, slots=True)
class PolicyDocumentInput:
    """Normalized policy document ready for chunking and ingestion."""

    doc_id: str
    title: str
    content: str
    valid_from: datetime | None = None


@dataclass(frozen=True, slots=True)
class IngestionStats:
    """Summary counts returned by a policy ingestion run."""

    inserted: int
    updated: int
    skipped: int
    deleted: int
    chunks_written: int


def _validate_chunk_params(
    *,
    strategy: str,
    max_words: int,
    overlap_words: int,
) -> None:
    if strategy not in ("whole_doc", "split"):
        raise ValueError(f"Unsupported chunk strategy: {strategy!r}")
    if isinstance(max_words, bool) or max_words <= 0:
        raise ValueError("max_words must be a positive integer")
    if isinstance(overlap_words, bool) or not (0 <= overlap_words < max_words):
        raise ValueError("overlap_words must satisfy 0 <= overlap_words < max_words")


def _split_paragraphs_into_chunks(
    clean_content: str,
    *,
    max_words: int,
    overlap_words: int,
) -> list[str]:
    paragraphs = [
        " ".join(part.split())
        for part in re.split(r"\n\s*\n", clean_content)
        if part.strip()
    ]
    step = max_words - overlap_words
    chunks: list[str] = []
    current_parts: list[str] = []
    current_word_count = 0

    def _flush_current() -> list[str]:
        nonlocal current_parts, current_word_count
        chunk_text = "\n\n".join(current_parts)
        chunks.append(chunk_text)
        if overlap_words == 0:
            tail: list[str] = []
        else:
            tail = " ".join(current_parts).split()[-overlap_words:]
        current_parts = []
        current_word_count = 0
        return tail

    def _consume_tokens(tokens: list[str]) -> None:
        nonlocal current_parts, current_word_count
        start = 0
        while start + max_words < len(tokens):
            chunks.append(" ".join(tokens[start : start + max_words]))
            start += step
        remainder = tokens[start:]
        if remainder:
            current_parts = [" ".join(remainder)]
            current_word_count = len(remainder)

    for paragraph in paragraphs:
        para_words = paragraph.split()
        para_len = len(para_words)

        if not current_parts:
            if para_len <= max_words:
                current_parts = [paragraph]
                current_word_count = para_len
            else:
                _consume_tokens(para_words)
            continue

        if current_word_count + para_len <= max_words:
            current_parts.append(paragraph)
            current_word_count += para_len
            continue

        tail_words = _flush_current()
        if tail_words and len(tail_words) + para_len <= max_words:
            current_parts = [" ".join(tail_words), paragraph]
            current_word_count = len(tail_words) + para_len
        elif tail_words:
            _consume_tokens(tail_words + para_words)
        elif para_len <= max_words:
            current_parts = [paragraph]
            current_word_count = para_len
        else:
            _consume_tokens(para_words)

    if current_parts:
        chunks.append("\n\n".join(current_parts))

    return chunks


def chunk_policy_text(
    title: str,
    content: str,
    *,
    strategy: ChunkStrategy = "whole_doc",
    max_words: int = 220,
    overlap_words: int = 40,
) -> list[str]:
    """Chunk a policy document while keeping its title attached to every chunk."""
    _validate_chunk_params(
        strategy=strategy,
        max_words=max_words,
        overlap_words=overlap_words,
    )
    clean_title = title.strip()
    clean_content = content.strip()
    if not clean_content:
        return [clean_title]

    prefix = f"{clean_title}\n\n"
    if strategy == "whole_doc" or len(clean_content.split()) <= max_words:
        return [f"{prefix}{clean_content}"]

    body_chunks = _split_paragraphs_into_chunks(
        clean_content,
        max_words=max_words,
        overlap_words=overlap_words,
    )
    return [f"{prefix}{body}" for body in body_chunks]


def compute_content_hash(
    title: str,
    content: str,
    *,
    chunk_strategy: str,
    embedding_model: str | None,
    max_words: int = 220,
    overlap_words: int = 40,
) -> str:
    """Compute a deterministic SHA-256 hash over content and indexing parameters."""
    payload: dict[str, str | int | None] = {
        "title": title,
        "content": content,
        "chunk_strategy": chunk_strategy,
        "embedding_model": embedding_model,
    }
    if chunk_strategy == "split":
        payload["max_words"] = max_words
        payload["overlap_words"] = overlap_words
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_tau2_policy_documents(documents_dir: Path) -> list[PolicyDocumentInput]:
    """Load sorted tau2-style JSON policy documents from a directory."""
    if not documents_dir.exists():
        raise FileNotFoundError(f"Policy documents directory does not exist: {documents_dir}")
    if not documents_dir.is_dir():
        raise NotADirectoryError(f"Policy documents path is not a directory: {documents_dir}")

    documents: list[PolicyDocumentInput] = []
    for path in sorted(documents_dir.glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Policy file must contain a JSON object: {path.name}")

        for field in ("id", "title", "content"):
            if field not in raw:
                raise ValueError(f"Policy file {path.name} is missing required field {field!r}")
            if not isinstance(raw[field], str):
                raise ValueError(
                    f"Policy file {path.name} field {field!r} must be a string"
                )

        doc_id = raw["id"].strip()
        if not doc_id:
            raise ValueError(f"Policy file {path.name} has an empty 'id' field")

        documents.append(
            PolicyDocumentInput(
                doc_id=doc_id,
                title=raw["title"],
                content=raw["content"],
            )
        )

    return documents


@dataclass(frozen=True, slots=True)
class _PendingDocument:
    doc: PolicyDocumentInput
    content_hash: str
    version: int
    chunks: list[str]


def ingest_policy_documents(
    session: Session,
    documents: Sequence[PolicyDocumentInput],
    *,
    embedder: TextEmbedder | None = None,
    chunk_strategy: ChunkStrategy = "whole_doc",
    max_words: int = 220,
    overlap_words: int = 40,
    delete_missing: bool = False,
) -> IngestionStats:
    """Ingest policy documents idempotently, embedding only new or changed docs."""
    _validate_chunk_params(
        strategy=chunk_strategy,
        max_words=max_words,
        overlap_words=overlap_words,
    )

    seen_ids: set[str] = set()
    for doc in documents:
        if not doc.doc_id or not doc.doc_id.strip():
            raise ValueError("doc_id must be a non-empty string")
        if doc.doc_id in seen_ids:
            raise ValueError(f"Duplicate doc_id in input batch: {doc.doc_id!r}")
        seen_ids.add(doc.doc_id)

    embedding_model = embedder.model_name if embedder is not None else None
    tx = session.begin_nested() if session.in_transaction() else session.begin()

    with tx:
        existing_docs = {
            row.doc_id: row for row in session.scalars(select(PolicyDocument)).all()
        }

        to_insert: list[_PendingDocument] = []
        to_update: list[tuple[PolicyDocument, _PendingDocument]] = []
        skipped = 0

        for doc in documents:
            content_hash = compute_content_hash(
                doc.title,
                doc.content,
                chunk_strategy=chunk_strategy,
                embedding_model=embedding_model,
                max_words=max_words,
                overlap_words=overlap_words,
            )
            existing = existing_docs.get(doc.doc_id)
            if existing is not None and existing.content_hash == content_hash:
                skipped += 1
                continue

            chunks = chunk_policy_text(
                doc.title,
                doc.content,
                strategy=chunk_strategy,
                max_words=max_words,
                overlap_words=overlap_words,
            )
            pending = _PendingDocument(
                doc=doc,
                content_hash=content_hash,
                version=1 if existing is None else existing.version + 1,
                chunks=chunks,
            )
            if existing is None:
                to_insert.append(pending)
            else:
                to_update.append((existing, pending))

        missing_ids = (
            [doc_id for doc_id in existing_docs if doc_id not in seen_ids]
            if delete_missing
            else []
        )

        if not to_insert and not to_update and not missing_ids:
            return IngestionStats(
                inserted=0,
                updated=0,
                skipped=skipped,
                deleted=0,
                chunks_written=0,
            )

        changed = [*to_insert, *(item for _, item in to_update)]
        all_new_chunk_texts = [text for item in changed for text in item.chunks]
        embeddings: list[list[float]] | None = None
        if embedder is not None and all_new_chunk_texts:
            embeddings = embedder.embed_documents(all_new_chunk_texts)
            if len(embeddings) != len(all_new_chunk_texts):
                raise ValueError(
                    "Embedder returned mismatched vector count: "
                    f"expected {len(all_new_chunk_texts)}, got {len(embeddings)}"
                )

        now = utcnow()
        updated_doc_ids = [item.doc.doc_id for _, item in to_update]

        if updated_doc_ids:
            session.execute(
                delete(PolicyChunk).where(PolicyChunk.doc_id.in_(updated_doc_ids))
            )
        if missing_ids:
            session.execute(delete(PolicyChunk).where(PolicyChunk.doc_id.in_(missing_ids)))
            session.execute(
                delete(PolicyDocument).where(PolicyDocument.doc_id.in_(missing_ids))
            )

        new_doc_rows = [
            PolicyDocument(
                doc_id=item.doc.doc_id,
                title=item.doc.title,
                version=1,
                content_hash=item.content_hash,
                valid_from=item.doc.valid_from if item.doc.valid_from is not None else now,
                updated_at=now,
            )
            for item in to_insert
        ]
        if new_doc_rows:
            session.add_all(new_doc_rows)

        for existing_row, item in to_update:
            existing_row.title = item.doc.title
            existing_row.content_hash = item.content_hash
            existing_row.version = item.version
            existing_row.updated_at = now
            if item.doc.valid_from is not None:
                existing_row.valid_from = item.doc.valid_from

        session.flush()

        is_postgres = session.get_bind().dialect.name == "postgresql"
        chunk_rows: list[PolicyChunk] = []
        offset = 0
        for item in changed:
            for idx, chunk_text in enumerate(item.chunks):
                search_vector = (
                    func.to_tsvector("english", chunk_text) if is_postgres else chunk_text
                )
                vector = embeddings[offset + idx] if embeddings is not None else None
                chunk_rows.append(
                    PolicyChunk(
                        id=f"{item.doc.doc_id}::c{idx}",
                        doc_id=item.doc.doc_id,
                        chunk_index=idx,
                        version=item.version,
                        text=chunk_text,
                        search_vector=search_vector,
                        embedding_model=embedding_model if vector is not None else None,
                        embedding=vector,
                    )
                )
            offset += len(item.chunks)

        if chunk_rows:
            session.add_all(chunk_rows)
            session.flush()

        return IngestionStats(
            inserted=len(to_insert),
            updated=len(to_update),
            skipped=skipped,
            deleted=len(missing_ids),
            chunks_written=len(chunk_rows),
        )
