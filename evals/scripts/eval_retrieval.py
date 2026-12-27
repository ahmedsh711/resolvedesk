"""Dev-only retrieval evaluation harness for tau2 banking_knowledge.

Hard guard: refuses any task ID outside the dev split and never echoes blocked IDs.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DOMAIN = "banking_knowledge"
DEFAULT_TOP_K = 10
DEFAULT_MODE = "bm25_baseline"
BM25_MODEL_NAME = "okapi-bm25-pure-python"
WHOLE_DOC_CHUNK_STRATEGY = "whole_doc"
SUPPORTED_MODES = (
    "bm25_baseline",
    "fts",
    "vector",
    "hybrid_rrf",
    "bm25",
    "hybrid_bm25_rrf",
)
UNWIRED_POSTGRES_MODES = frozenset(
    {"fts", "vector", "hybrid_rrf", "bm25", "hybrid_bm25_rrf"}
)

SCRIPT_DIR = Path(__file__).resolve().parent
EVALS_DIR = SCRIPT_DIR.parent
REPO_ROOT = EVALS_DIR.parent
DEFAULT_SPLIT_PATH = EVALS_DIR / "splits" / "banking_knowledge_v1.json"
DEFAULT_DATA_DIR = EVALS_DIR / ".vendor" / "tau2-bench" / "data"
DOMAIN_DIR = Path("tau2") / "domains" / DOMAIN
DEFAULT_TASKS_PATH = DEFAULT_DATA_DIR / DOMAIN_DIR / "tasks.json"
DEFAULT_DOCUMENTS_DIR = DEFAULT_DATA_DIR / DOMAIN_DIR / "documents"

_TOKEN_RE = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class RetrievalTask:
    """Single dev-split retrieval task with normalized query and unique required doc IDs."""

    task_id: str
    query: str
    required_doc_ids: tuple[str, ...]


@dataclass(frozen=True)
class PolicyDocRecord:
    """Single policy document loaded from a JSON file."""

    doc_id: str
    title: str
    content: str


@dataclass(frozen=True)
class RetrievedDoc:
    """Ranked document returned by a retriever."""

    doc_id: str
    score: float


@dataclass(frozen=True)
class TaskEvalResult:
    """Per-task retrieval metrics and timing."""

    task_id: str
    num_required: int
    recall_at_5: float
    recall_at_10: float
    oracle_recall_at_5: float
    oracle_recall_at_10: float
    reciprocal_rank: float
    latency_ms: float
    retrieved_doc_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "num_required": self.num_required,
            "recall_at_5": self.recall_at_5,
            "recall_at_10": self.recall_at_10,
            "oracle_recall_at_5": self.oracle_recall_at_5,
            "oracle_recall_at_10": self.oracle_recall_at_10,
            "reciprocal_rank": self.reciprocal_rank,
            "latency_ms": self.latency_ms,
            "retrieved_doc_ids": list(self.retrieved_doc_ids),
        }


@dataclass(frozen=True)
class RetrievalEvalReport:
    """Aggregate and per-task retrieval evaluation report."""

    mode: str
    model_name: str
    chunk_strategy: str
    git_commit: str
    num_tasks: int
    recall_at_5: float
    recall_at_10: float
    oracle_recall_at_5: float
    oracle_recall_at_10: float
    mrr: float
    p50_ms: float
    p95_ms: float
    cost_usd: float
    index_time_s: float
    tasks: tuple[TaskEvalResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "model_name": self.model_name,
            "chunk_strategy": self.chunk_strategy,
            "git_commit": self.git_commit,
            "num_tasks": self.num_tasks,
            "recall_at_5": self.recall_at_5,
            "recall_at_10": self.recall_at_10,
            "oracle_recall_at_5": self.oracle_recall_at_5,
            "oracle_recall_at_10": self.oracle_recall_at_10,
            "mrr": self.mrr,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "cost_usd": self.cost_usd,
            "index_time_s": self.index_time_s,
            "tasks": [task.to_dict() for task in self.tasks],
        }


def load_dev_split_ids(split_path: Path) -> set[str]:
    """Load and return only the dev task ID set from the split JSON file."""
    raw: object = json.loads(split_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in split file: {split_path}")
    dev_value = raw.get("dev")
    if not isinstance(dev_value, list) or not all(isinstance(item, str) for item in dev_value):
        raise ValueError("Split file field 'dev' must be a list of strings")
    for key in ("val", "test"):
        if key in raw:
            value = raw[key]
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"Split file field '{key}' must be a list of strings")
    return set(dev_value)


def _validate_requested_dev_ids(
    dev_ids: set[str],
    task_ids: Sequence[str],
) -> list[str]:
    if not task_ids:
        raise ValueError("task_ids must not be empty")
    validated: list[str] = []
    for raw_id in task_ids:
        tid = str(raw_id)
        if tid not in dev_ids:
            raise ValueError("Refusing to load task ID outside the dev split")
        validated.append(tid)
    return validated


def _normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


def _extract_query(task: dict[str, Any]) -> str:
    user_scenario = task.get("user_scenario")
    if isinstance(user_scenario, dict):
        instructions = user_scenario.get("instructions")
        if isinstance(instructions, str):
            normalized = _normalize_whitespace(instructions)
            if normalized:
                return normalized
    description = task.get("description")
    if isinstance(description, dict):
        purpose = description.get("purpose")
        if isinstance(purpose, str):
            return _normalize_whitespace(purpose)
    return ""


def _extract_required_docs(task: dict[str, Any]) -> tuple[str, ...]:
    raw_docs = task.get("required_documents", [])
    if not isinstance(raw_docs, list):
        return ()
    seen: set[str] = set()
    ordered: list[str] = []
    for item in raw_docs:
        if isinstance(item, str) and item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


def load_dev_retrieval_tasks(
    tasks_path: Path,
    split_path: Path,
    *,
    limit: int | None = None,
    task_ids: Sequence[str] | None = None,
) -> list[RetrievalTask]:
    """Load retrieval tasks strictly filtered to the dev split.

    Raises ValueError without echoing blocked IDs if task_ids contains any non-dev ID.
    Never stores or inspects task payloads outside dev_ids.
    """
    if limit is not None and limit < 1:
        raise ValueError(f"limit must be >= 1, got {limit}")

    dev_ids = load_dev_split_ids(split_path)
    requested_ids: list[str] | None = None
    if task_ids is not None:
        requested_ids = _validate_requested_dev_ids(dev_ids, task_ids)

    raw_tasks: object = json.loads(tasks_path.read_text(encoding="utf-8"))
    if not isinstance(raw_tasks, list):
        raise ValueError(f"Expected JSON list in tasks file: {tasks_path}")

    dev_tasks_by_id: dict[str, RetrievalTask] = {}
    ordered_dev_ids: list[str] = []
    for entry in raw_tasks:
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get("id")
        if raw_id is None:
            continue
        tid = str(raw_id)
        # Hard guard: ignore any non-dev task before reading content fields.
        if tid not in dev_ids:
            continue
        dev_tasks_by_id[tid] = RetrievalTask(
            task_id=tid,
            query=_extract_query(entry),
            required_doc_ids=_extract_required_docs(entry),
        )
        ordered_dev_ids.append(tid)

    if requested_ids is not None:
        selected: list[RetrievalTask] = []
        for tid in requested_ids:
            if tid not in dev_tasks_by_id:
                raise ValueError(f"Requested dev task ID not found in tasks file: {tid}")
            selected.append(dev_tasks_by_id[tid])
    else:
        selected = [dev_tasks_by_id[tid] for tid in ordered_dev_ids]

    if limit is not None:
        selected = selected[:limit]
    return selected


def load_policy_documents(documents_dir: Path) -> list[PolicyDocRecord]:
    """Load policy documents from sorted *.json files in documents_dir."""
    if not documents_dir.is_dir():
        raise FileNotFoundError(f"Documents directory not found: {documents_dir}")

    records: list[PolicyDocRecord] = []
    for path in sorted(documents_dir.glob("*.json")):
        raw: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Expected JSON object in policy document: {path}")
        doc_id = raw.get("id")
        title = raw.get("title")
        content = raw.get("content")
        if not isinstance(doc_id, str) or not doc_id:
            raise ValueError(f"Policy document missing valid string 'id': {path}")
        if not isinstance(title, str) or not isinstance(content, str):
            raise ValueError(f"Policy document missing string 'title'/'content': {path}")
        records.append(PolicyDocRecord(doc_id=doc_id, title=title, content=content))
    return records


def tokenize_text(text: str) -> list[str]:
    """Lowercase alphanumeric tokenizer."""
    return _TOKEN_RE.findall(text.lower())


class Bm25BaselineRetriever:
    """Deterministic pure-Python Okapi BM25 retriever (whole-document index).

    Uses parameters k1=1.5, b=0.75 and the non-negative Lucene BM25 IDF variant:
    idf(t) = ln((N - df(t) + 0.5) / (df(t) + 0.5) + 1.0)
    so frequent terms remain non-negative on small and large corpora alike.
    """

    def __init__(
        self,
        documents: Sequence[PolicyDocRecord],
        *,
        k1: float = 1.5,
        b: float = 0.75,
    ) -> None:
        self._k1 = k1
        self._b = b
        self._doc_ids: list[str] = []
        self._doc_freqs: list[Counter[str]] = []
        self._doc_lengths: list[int] = []
        document_frequency: Counter[str] = Counter()

        for doc in documents:
            tokens = tokenize_text(f"{doc.title}\n{doc.content}")
            term_counts = Counter(tokens)
            self._doc_ids.append(doc.doc_id)
            self._doc_freqs.append(term_counts)
            self._doc_lengths.append(len(tokens))
            for term in term_counts:
                document_frequency[term] += 1

        n_docs = len(self._doc_ids)
        self._avgdl = (sum(self._doc_lengths) / n_docs) if n_docs > 0 else 0.0
        self._idf: dict[str, float] = {
            term: math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
            for term, df in document_frequency.items()
        }

    def search(self, query: str, top_k: int = DEFAULT_TOP_K) -> list[RetrievedDoc]:
        """Return top_k documents ranked by (-score, doc_id)."""
        if top_k < 0:
            raise ValueError(f"top_k must be >= 0, got {top_k}")
        if top_k == 0 or not self._doc_ids:
            return []

        query_tokens = tokenize_text(query)
        if not query_tokens:
            return []

        k1 = self._k1
        b = self._b
        avgdl = self._avgdl
        scored: list[RetrievedDoc] = []

        for doc_id, term_counts, doc_len in zip(
            self._doc_ids, self._doc_freqs, self._doc_lengths, strict=True
        ):
            score = 0.0
            if doc_len > 0 and avgdl > 0.0:
                norm = k1 * (1.0 - b + b * (doc_len / avgdl))
                for token in query_tokens:
                    tf = term_counts.get(token, 0)
                    if tf == 0:
                        continue
                    idf = self._idf.get(token, 0.0)
                    score += idf * (tf * (k1 + 1.0)) / (tf + norm)
            scored.append(RetrievedDoc(doc_id=doc_id, score=score))

        scored.sort(key=lambda item: (-item.score, item.doc_id))
        return scored[:top_k]


def recall_at_k(
    retrieved_doc_ids: Sequence[str],
    required_doc_ids: Sequence[str],
    k: int,
) -> float:
    """Fraction of unique required_doc_ids found in the first k unique retrieved_doc_ids."""
    if k < 0:
        raise ValueError(f"k must be >= 0, got {k}")
    unique_required = set(required_doc_ids)
    if not unique_required or k == 0:
        return 0.0
    top_unique = list(dict.fromkeys(retrieved_doc_ids))[:k]
    hits = len(unique_required.intersection(top_unique))
    return hits / len(unique_required)


def oracle_recall_at_k(required_doc_ids: Sequence[str], k: int) -> float:
    """Theoretical maximum Recall@k given the number of unique required documents."""
    if k < 0:
        raise ValueError(f"k must be >= 0, got {k}")
    unique_required = set(required_doc_ids)
    if not unique_required or k == 0:
        return 0.0
    return min(len(unique_required), k) / len(unique_required)


def reciprocal_rank(
    retrieved_doc_ids: Sequence[str],
    required_doc_ids: Sequence[str],
) -> float:
    """Reciprocal 1-indexed rank of the first unique retrieved doc in required_doc_ids."""
    unique_required = set(required_doc_ids)
    if not unique_required:
        return 0.0
    for rank, doc_id in enumerate(dict.fromkeys(retrieved_doc_ids), start=1):
        if doc_id in unique_required:
            return 1.0 / rank
    return 0.0


def percentile(values: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile (matching numpy's default 'linear' method).

    Returns 0.0 for an empty sequence.
    """
    if not 0.0 <= pct <= 100.0:
        raise ValueError(f"pct must be between 0 and 100, got {pct}")
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (rank - lo))


def _get_git_commit() -> str:
    git_exe = shutil.which("git")
    if git_exe is None:
        return "unknown"
    result = subprocess.run(  # noqa: S603
        [git_exe, "rev-parse", "HEAD"],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return "unknown"
    return result.stdout.strip() or "unknown"


def evaluate_retriever(
    tasks: Sequence[RetrievalTask],
    search_fn: Callable[[str, int], Sequence[RetrievedDoc]],
    *,
    top_k: int = DEFAULT_TOP_K,
    mode: str,
    model_name: str,
    chunk_strategy: str = WHOLE_DOC_CHUNK_STRATEGY,
    cost_usd: float = 0.0,
    index_time_s: float = 0.0,
) -> RetrievalEvalReport:
    """Evaluate search_fn across dev tasks and return aggregate and per-task metrics."""
    if top_k < 1:
        raise ValueError(f"top_k must be >= 1, got {top_k}")

    per_task: list[TaskEvalResult] = []
    latencies_ms: list[float] = []

    for task in tasks:
        t0 = time.perf_counter()
        hits = search_fn(task.query, top_k)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)

        retrieved_ids = tuple(hit.doc_id for hit in hits)
        per_task.append(
            TaskEvalResult(
                task_id=task.task_id,
                num_required=len(set(task.required_doc_ids)),
                recall_at_5=recall_at_k(retrieved_ids, task.required_doc_ids, 5),
                recall_at_10=recall_at_k(retrieved_ids, task.required_doc_ids, 10),
                oracle_recall_at_5=oracle_recall_at_k(task.required_doc_ids, 5),
                oracle_recall_at_10=oracle_recall_at_k(task.required_doc_ids, 10),
                reciprocal_rank=reciprocal_rank(retrieved_ids, task.required_doc_ids),
                latency_ms=elapsed_ms,
                retrieved_doc_ids=retrieved_ids,
            )
        )

    num_tasks = len(per_task)
    if num_tasks > 0:
        mean_r5 = sum(r.recall_at_5 for r in per_task) / num_tasks
        mean_r10 = sum(r.recall_at_10 for r in per_task) / num_tasks
        mean_or5 = sum(r.oracle_recall_at_5 for r in per_task) / num_tasks
        mean_or10 = sum(r.oracle_recall_at_10 for r in per_task) / num_tasks
        mean_mrr = sum(r.reciprocal_rank for r in per_task) / num_tasks
    else:
        mean_r5 = 0.0
        mean_r10 = 0.0
        mean_or5 = 0.0
        mean_or10 = 0.0
        mean_mrr = 0.0

    return RetrievalEvalReport(
        mode=mode,
        model_name=model_name,
        chunk_strategy=chunk_strategy,
        git_commit=_get_git_commit(),
        num_tasks=num_tasks,
        recall_at_5=mean_r5,
        recall_at_10=mean_r10,
        oracle_recall_at_5=mean_or5,
        oracle_recall_at_10=mean_or10,
        mrr=mean_mrr,
        p50_ms=percentile(latencies_ms, 50.0),
        p95_ms=percentile(latencies_ms, 95.0),
        cost_usd=cost_usd,
        index_time_s=index_time_s,
        tasks=tuple(per_task),
    )


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    env_data_dir = os.getenv("TAU2_DATA_DIR")
    if env_data_dir:
        base_data_dir = Path(env_data_dir)
        default_tasks_path = base_data_dir / DOMAIN_DIR / "tasks.json"
        default_documents_dir = base_data_dir / DOMAIN_DIR / "documents"
    else:
        default_tasks_path = DEFAULT_TASKS_PATH
        default_documents_dir = DEFAULT_DOCUMENTS_DIR

    parser = argparse.ArgumentParser(
        description="Evaluate document retrieval modes on dev-split banking_knowledge tasks."
    )
    parser.add_argument(
        "--mode",
        choices=SUPPORTED_MODES,
        default=DEFAULT_MODE,
        help=f"Retrieval mode to evaluate (default: {DEFAULT_MODE}).",
    )
    parser.add_argument(
        "--split-path",
        type=Path,
        default=DEFAULT_SPLIT_PATH,
        help="Path to split JSON file.",
    )
    parser.add_argument(
        "--tasks-path",
        type=Path,
        default=default_tasks_path,
        help="Path to banking_knowledge tasks.json file.",
    )
    parser.add_argument(
        "--documents-dir",
        type=Path,
        default=default_documents_dir,
        help="Directory containing policy document JSON files.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional maximum number of dev tasks to evaluate.",
    )
    parser.add_argument(
        "--task-ids",
        nargs="+",
        default=None,
        help="Explicit dev task IDs to evaluate (must all belong to the dev split).",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=DEFAULT_TOP_K,
        help=f"Number of documents retrieved per query (default: {DEFAULT_TOP_K}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate split and arguments and print a JSON summary without searching.",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write the JSON evaluation report.",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def _run_mode(
    mode: str,
    *,
    tasks: Sequence[RetrievalTask],
    documents_dir: Path,
    top_k: int,
) -> RetrievalEvalReport:
    if mode == "bm25_baseline":
        documents = load_policy_documents(documents_dir)
        t0 = time.perf_counter()
        retriever = Bm25BaselineRetriever(documents)
        index_time_s = time.perf_counter() - t0
        return evaluate_retriever(
            tasks,
            retriever.search,
            top_k=top_k,
            mode=mode,
            model_name=BM25_MODEL_NAME,
            chunk_strategy=WHOLE_DOC_CHUNK_STRATEGY,
            cost_usd=0.0,
            index_time_s=index_time_s,
        )
    if mode in UNWIRED_POSTGRES_MODES:
        raise NotImplementedError(
            f"Mode '{mode}' is not implemented yet; Postgres retrieval modes are wired later."
        )
    raise ValueError(f"Unsupported mode: {mode}")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)

    try:
        if args.limit is not None and args.limit < 1:
            raise ValueError(f"limit must be >= 1, got {args.limit}")
        if args.top_k < 1:
            raise ValueError(f"top_k must be >= 1, got {args.top_k}")

        dev_ids = load_dev_split_ids(args.split_path)
        if args.task_ids is not None:
            selected_ids = _validate_requested_dev_ids(dev_ids, args.task_ids)
        else:
            selected_ids = sorted(dev_ids)
        if args.limit is not None:
            selected_ids = selected_ids[: args.limit]

        if args.dry_run:
            summary: dict[str, Any] = {
                "dry_run": True,
                "mode": args.mode,
                "num_tasks": len(selected_ids),
                "top_k": args.top_k,
                "cost_usd": 0.0,
                "estimated_cost_usd": "$0.00",
                "git_commit": _get_git_commit(),
                "split_path": str(args.split_path),
                "tasks_path": str(args.tasks_path),
                "documents_dir": str(args.documents_dir),
            }
            if args.output_json is not None:
                _write_json(args.output_json, summary)
            print(json.dumps(summary, indent=2))
            return 0

        if args.mode in UNWIRED_POSTGRES_MODES:
            raise NotImplementedError(
                f"Mode '{args.mode}' is not implemented yet; Postgres retrieval modes "
                "are wired later."
            )

        tasks = load_dev_retrieval_tasks(
            args.tasks_path,
            args.split_path,
            limit=args.limit,
            task_ids=args.task_ids,
        )
        report = _run_mode(
            args.mode,
            tasks=tasks,
            documents_dir=args.documents_dir,
            top_k=args.top_k,
        )
    except NotImplementedError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    payload = report.to_dict()
    if args.output_json is not None:
        _write_json(args.output_json, payload)
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
