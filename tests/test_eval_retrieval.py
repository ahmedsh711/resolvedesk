from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "evals" / "scripts"
SPLIT_PATH = REPO_ROOT / "evals" / "splits" / "banking_knowledge_v1.json"


def _load_eval_retrieval() -> ModuleType:
    name = "rd_eval_retrieval"
    path = SCRIPTS_DIR / "eval_retrieval.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _write_synthetic_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    split_path = tmp_path / "split.json"
    split_data = {
        "domain": "banking_knowledge",
        "seed": 42,
        "dev": ["dev_task_01", "dev_task_02", "dev_task_03"],
        "val": ["val_task_secret_99"],
        "test": ["test_task_secret_88"],
    }
    split_path.write_text(json.dumps(split_data), encoding="utf-8")

    tasks_path = tmp_path / "tasks.json"
    tasks_data = [
        {
            "id": "val_task_secret_99",
            "user_scenario": {"instructions": "DO NOT READ VAL"},
            "required_documents": ["doc_val"],
        },
        {
            "id": "test_task_secret_88",
            "user_scenario": {"instructions": "DO NOT READ TEST"},
            "required_documents": ["doc_test"],
        },
        {
            "id": "dev_task_01",
            "user_scenario": {"instructions": "  What is the   wire transfer   fee?  "},
            "description": {"purpose": "Fallback purpose one"},
            "required_documents": ["doc_wire", "doc_fees", "doc_wire"],
        },
        {
            "id": "dev_task_02",
            "user_scenario": {"instructions": ""},
            "description": {"purpose": "  Lost debit card replacement  "},
            "required_documents": ["doc_card"],
        },
        {
            "id": "dev_task_03",
            "user_scenario": {"instructions": {"structured": "not a string"}},
            "description": {"purpose": "Overdraft protection rules"},
            "required_documents": ["doc_overdraft"],
        },
    ]
    tasks_path.write_text(json.dumps(tasks_data), encoding="utf-8")

    docs_dir = tmp_path / "documents"
    docs_dir.mkdir()
    docs = [
        {
            "id": "doc_wire",
            "title": "Wire Transfer Fees",
            "content": "Domestic wire transfer fee is 25 dollars and international is 45 dollars.",
        },
        {
            "id": "doc_card",
            "title": "Debit Card Replacement",
            "content": "If your debit card is lost or stolen, request a free replacement card.",
        },
        {
            "id": "doc_overdraft",
            "title": "Overdraft Protection",
            "content": "Overdraft protection transfers funds from linked savings to checking.",
        },
        {
            "id": "doc_fees",
            "title": "Account Fee Schedule",
            "content": "Monthly maintenance fee waived with qualifying direct deposit.",
        },
    ]
    for idx, doc in enumerate(docs):
        (docs_dir / f"{idx:02d}_{doc['id']}.json").write_text(
            json.dumps(doc), encoding="utf-8"
        )
    return split_path, tasks_path, docs_dir


def test_load_dev_split_ids_and_real_split() -> None:
    mod = _load_eval_retrieval()
    dev_ids = mod.load_dev_split_ids(SPLIT_PATH)
    assert isinstance(dev_ids, set)
    assert len(dev_ids) == 30


def test_dev_only_guard_blocks_val_test_without_echoing_ids(tmp_path: Path) -> None:
    mod = _load_eval_retrieval()
    split_path, tasks_path, _ = _write_synthetic_fixture(tmp_path)

    for blocked_id in ("val_task_secret_99", "test_task_secret_88", "unknown_task_77"):
        with pytest.raises(ValueError) as exc_info:
            mod.load_dev_retrieval_tasks(tasks_path, split_path, task_ids=[blocked_id])
        assert blocked_id not in str(exc_info.value)

    with pytest.raises(ValueError) as mixed_exc:
        mod.load_dev_retrieval_tasks(
            tasks_path, split_path, task_ids=["dev_task_01", "test_task_secret_88"]
        )
    assert "test_task_secret_88" not in str(mixed_exc.value)

    with pytest.raises(ValueError):
        mod.load_dev_retrieval_tasks(tasks_path, split_path, task_ids=[])

    with pytest.raises(ValueError):
        mod.load_dev_retrieval_tasks(tasks_path, split_path, limit=0)

    tasks = mod.load_dev_retrieval_tasks(tasks_path, split_path)
    assert [t.task_id for t in tasks] == ["dev_task_01", "dev_task_02", "dev_task_03"]
    assert tasks[0].query == "What is the wire transfer fee?"
    assert tasks[0].required_doc_ids == ("doc_wire", "doc_fees")
    assert tasks[1].query == "Lost debit card replacement"
    assert tasks[2].query == "Overdraft protection rules"

    limited = mod.load_dev_retrieval_tasks(tasks_path, split_path, limit=2)
    assert [t.task_id for t in limited] == ["dev_task_01", "dev_task_02"]

    subset = mod.load_dev_retrieval_tasks(
        tasks_path, split_path, task_ids=["dev_task_03", "dev_task_01", "dev_task_03"]
    )
    assert [t.task_id for t in subset] == ["dev_task_03", "dev_task_01"]


def test_load_policy_documents(tmp_path: Path) -> None:
    mod = _load_eval_retrieval()
    _, _, docs_dir = _write_synthetic_fixture(tmp_path)

    docs = mod.load_policy_documents(docs_dir)
    assert [d.doc_id for d in docs] == ["doc_wire", "doc_card", "doc_overdraft", "doc_fees"]
    assert docs[0].title == "Wire Transfer Fees"
    assert "25 dollars" in docs[0].content


def test_metrics_recall_oracle_mrr_and_percentile() -> None:
    mod = _load_eval_retrieval()

    # Recall@k with deduplication on both retrieved and required
    assert mod.recall_at_k(["a", "a", "b", "c"], ["b", "b", "d"], 2) == pytest.approx(0.5)
    assert mod.recall_at_k(["a", "b"], [], 5) == 0.0
    assert mod.recall_at_k(["a", "b"], ["a", "b"], 0) == 0.0
    assert mod.recall_at_k(["x", "y", "a"], ["a", "b"], 2) == pytest.approx(0.0)
    assert mod.recall_at_k(["x", "y", "a"], ["a", "b"], 3) == pytest.approx(0.5)

    # Oracle Recall@k ceiling
    twenty_docs = [f"d{i}" for i in range(20)]
    assert mod.oracle_recall_at_k(twenty_docs, 10) == pytest.approx(0.5)
    assert mod.oracle_recall_at_k(twenty_docs, 5) == pytest.approx(0.25)
    assert mod.oracle_recall_at_k(["d1", "d2", "d1"], 5) == pytest.approx(1.0)
    assert mod.oracle_recall_at_k([], 10) == 0.0

    # Reciprocal rank (1-indexed, deduplicated)
    assert mod.reciprocal_rank(["x", "x", "a", "b"], ["a", "b"]) == pytest.approx(0.5)
    assert mod.reciprocal_rank(["a", "b"], ["a"]) == pytest.approx(1.0)
    assert mod.reciprocal_rank(["x", "y"], ["a"]) == 0.0
    assert mod.reciprocal_rank(["a"], []) == 0.0

    # Linear-interpolated percentile
    assert mod.percentile([], 50.0) == 0.0
    assert mod.percentile([7.0], 95.0) == pytest.approx(7.0)
    assert mod.percentile([10.0, 20.0, 30.0, 40.0], 50.0) == pytest.approx(25.0)
    assert mod.percentile([10.0, 20.0, 30.0, 40.0], 95.0) == pytest.approx(38.5)
    with pytest.raises(ValueError):
        mod.percentile([1.0, 2.0], 101.0)


def test_tokenize_and_bm25_baseline_ranks_matching_doc_first(tmp_path: Path) -> None:
    mod = _load_eval_retrieval()
    assert mod.tokenize_text("Wire-Transfer Fee: $25.00!") == [
        "wire",
        "transfer",
        "fee",
        "25",
        "00",
    ]

    _, _, docs_dir = _write_synthetic_fixture(tmp_path)
    docs = mod.load_policy_documents(docs_dir)
    retriever = mod.Bm25BaselineRetriever(docs)

    wire_hits = retriever.search("wire transfer fee", top_k=3)
    assert len(wire_hits) == 3
    assert wire_hits[0].doc_id == "doc_wire"
    assert wire_hits[0].score > wire_hits[1].score

    card_hits = retriever.search("lost debit card replacement", top_k=2)
    assert card_hits[0].doc_id == "doc_card"

    # Deterministic tie-breaking by doc_id when query matches nothing
    empty_hits = retriever.search("zzzznonexistent", top_k=4)
    assert [h.doc_id for h in empty_hits] == ["doc_card", "doc_fees", "doc_overdraft", "doc_wire"]
    assert all(h.score == 0.0 for h in empty_hits)

    # Empty query or empty corpus
    assert retriever.search("   ", top_k=3) == []
    assert retriever.search("wire", top_k=0) == []
    assert mod.Bm25BaselineRetriever([]).search("wire", top_k=5) == []


def test_evaluate_retriever_report_and_json_serialization(tmp_path: Path) -> None:
    mod = _load_eval_retrieval()
    split_path, tasks_path, docs_dir = _write_synthetic_fixture(tmp_path)
    tasks = mod.load_dev_retrieval_tasks(tasks_path, split_path)
    docs = mod.load_policy_documents(docs_dir)
    retriever = mod.Bm25BaselineRetriever(docs)

    report = mod.evaluate_retriever(
        tasks,
        retriever.search,
        top_k=10,
        mode="bm25_baseline",
        model_name="okapi-bm25-pure-python",
        chunk_strategy="whole_doc",
        cost_usd=0.0,
        index_time_s=0.012,
    )
    assert report.num_tasks == 3
    assert report.mode == "bm25_baseline"
    assert report.model_name == "okapi-bm25-pure-python"
    assert report.chunk_strategy == "whole_doc"
    assert report.cost_usd == 0.0
    assert report.index_time_s == pytest.approx(0.012)
    assert report.recall_at_5 == pytest.approx(1.0)
    assert report.recall_at_10 == pytest.approx(1.0)
    assert report.oracle_recall_at_5 == pytest.approx(1.0)
    assert report.oracle_recall_at_10 == pytest.approx(1.0)
    assert report.mrr == pytest.approx(1.0)
    assert report.p50_ms >= 0.0
    assert report.p95_ms >= report.p50_ms
    assert len(report.tasks) == 3

    payload = report.to_dict()
    serialized = json.loads(json.dumps(payload))
    for key in (
        "mode",
        "model_name",
        "chunk_strategy",
        "git_commit",
        "num_tasks",
        "recall_at_5",
        "recall_at_10",
        "oracle_recall_at_5",
        "oracle_recall_at_10",
        "mrr",
        "p50_ms",
        "p95_ms",
        "cost_usd",
        "index_time_s",
        "tasks",
    ):
        assert key in serialized
    assert len(serialized["tasks"]) == 3


def test_cli_dry_run_and_bm25_baseline_and_unwired_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_eval_retrieval()
    split_path, tasks_path, docs_dir = _write_synthetic_fixture(tmp_path)

    # Dry run validates split without running search and prints JSON summary
    rc = mod.main(
        [
            "--mode",
            "bm25_baseline",
            "--split-path",
            str(split_path),
            "--tasks-path",
            str(tmp_path / "does_not_need_to_exist.json"),
            "--documents-dir",
            str(tmp_path / "missing_docs"),
            "--limit",
            "2",
            "--dry-run",
        ]
    )
    assert rc == 0
    dry_payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert dry_payload["dry_run"] is True
    assert dry_payload["mode"] == "bm25_baseline"
    assert dry_payload["num_tasks"] == 2
    assert dry_payload["cost_usd"] == 0.0

    # Dry run blocks val/test IDs without echoing them
    rc_blocked = mod.main(
        [
            "--mode",
            "bm25_baseline",
            "--split-path",
            str(split_path),
            "--task-ids",
            "val_task_secret_99",
            "--dry-run",
        ]
    )
    assert rc_blocked != 0
    err_text = capsys.readouterr().err
    assert "val_task_secret_99" not in err_text

    # Full bm25_baseline run writes output JSON
    out_json = tmp_path / "results" / "bm25.json"
    rc_run = mod.main(
        [
            "--mode",
            "bm25_baseline",
            "--split-path",
            str(split_path),
            "--tasks-path",
            str(tasks_path),
            "--documents-dir",
            str(docs_dir),
            "--top-k",
            "10",
            "--output-json",
            str(out_json),
        ]
    )
    assert rc_run == 0
    assert out_json.is_file()
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["mode"] == "bm25_baseline"
    assert report["num_tasks"] == 3
    assert report["recall_at_10"] == pytest.approx(1.0)
    assert report["mrr"] == pytest.approx(1.0)
    capsys.readouterr()

    # Postgres modes require a database URL when not in --dry-run mode.
    rc_missing_db = mod.main(
        [
            "--mode",
            "hybrid_rrf",
            "--split-path",
            str(split_path),
            "--tasks-path",
            str(tasks_path),
            "--documents-dir",
            str(docs_dir),
            "--database-url",
            "",
        ]
    )
    assert rc_missing_db != 0
    err_missing_db = capsys.readouterr().err
    assert "hybrid_rrf" in err_missing_db
    assert "DATABASE_URL" in err_missing_db


def test_postgres_dry_run_and_duplicate_task_ids(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_eval_retrieval()
    split_path, _, _ = _write_synthetic_fixture(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    # Vector/hybrid dry-run resolves default embedding model without DB URL or model load.
    rc_hybrid = mod.main(
        [
            "--mode",
            "hybrid_rrf",
            "--split-path",
            str(split_path),
            "--tasks-path",
            str(tmp_path / "missing_tasks.json"),
            "--documents-dir",
            str(tmp_path / "missing_docs"),
            "--task-ids",
            "dev_task_01",
            "dev_task_02",
            "dev_task_01",
            "--dry-run",
        ]
    )
    assert rc_hybrid == 0
    hybrid_payload = json.loads(capsys.readouterr().out)
    assert hybrid_payload["dry_run"] is True
    assert hybrid_payload["mode"] == "hybrid_rrf"
    assert hybrid_payload["embedding_model"] == "BAAI/bge-small-en-v1.5"
    assert hybrid_payload["num_tasks"] == 2

    # FTS dry-run keeps embedding_model empty.
    rc_fts = mod.main(
        [
            "--mode",
            "fts",
            "--split-path",
            str(split_path),
            "--tasks-path",
            str(tmp_path / "missing_tasks.json"),
            "--documents-dir",
            str(tmp_path / "missing_docs"),
            "--dry-run",
        ]
    )
    assert rc_fts == 0
    fts_payload = json.loads(capsys.readouterr().out)
    assert fts_payload["embedding_model"] == ""


def test_postgres_cli_wiring_with_fakes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import dataclass

    mod = _load_eval_retrieval()
    split_path, tasks_path, docs_dir = _write_synthetic_fixture(tmp_path)

    events: dict[str, Any] = {
        "embedders": [],
        "rerankers": [],
        "ingest_calls": [],
        "retriever_kwargs": [],
        "disposed": 0,
    }

    @dataclass(frozen=True)
    class _FakeStats:
        inserted: int
        updated: int
        skipped: int
        deleted: int
        chunks_written: int

    @dataclass(frozen=True)
    class _FakePassage:
        chunk_id: str
        doc_id: str
        title: str
        text: str
        score: float
        version: int

    class _FakeSessionCtx:
        def __enter__(self) -> object:
            return object()

        def __exit__(self, *args: object) -> None:
            return None

    class _FakeEngine:
        def dispose(self) -> None:
            events["disposed"] += 1

    class _FakeEmbedder:
        def __init__(
            self,
            *,
            model_name: str,
            batch_size: int = 32,
            cache_dir: str | None = None,
        ) -> None:
            events["embedders"].append(
                {"model_name": model_name, "batch_size": batch_size, "cache_dir": cache_dir}
            )
            self.model_name = model_name

    class _FakeReranker:
        def __init__(self, *, model_name: str, cache_dir: str | None = None) -> None:
            events["rerankers"].append({"model_name": model_name, "cache_dir": cache_dir})
            self.model_name = model_name

    class _FakeRetriever:
        def __init__(self, session_factory: object, **kwargs: Any) -> None:
            events["retriever_kwargs"].append(kwargs)

        def search(self, query: str, *, top_k: int = 10) -> list[_FakePassage]:
            lower = query.lower()
            if "wire" in lower:
                return [
                    _FakePassage("doc_wire::c0", "doc_wire", "Wire", "text", 0.9, 1),
                    _FakePassage("doc_fees::c0", "doc_fees", "Fees", "text", 0.5, 1),
                ][:top_k]
            if "card" in lower:
                return [_FakePassage("doc_card::c0", "doc_card", "Card", "text", 0.8, 1)][:top_k]
            return [
                _FakePassage("doc_overdraft::c0", "doc_overdraft", "Overdraft", "text", 0.7, 1)
            ][:top_k]

    def _fake_ingest(session: object, documents: list[Any], **kwargs: Any) -> _FakeStats:
        events["ingest_calls"].append({"doc_count": len(documents), **kwargs})
        if len(events["ingest_calls"]) == 1:
            return _FakeStats(
                inserted=len(documents),
                updated=0,
                skipped=0,
                deleted=0,
                chunks_written=len(documents),
            )
        return _FakeStats(
            inserted=0,
            updated=0,
            skipped=len(documents),
            deleted=0,
            chunks_written=0,
        )

    fake_bank = ModuleType("resolvedesk_bank")
    fake_bank.FastEmbedTextEmbedder = _FakeEmbedder  # type: ignore[attr-defined]
    fake_bank.FastEmbedReranker = _FakeReranker  # type: ignore[attr-defined]
    fake_bank.PostgresPolicyRetriever = _FakeRetriever  # type: ignore[attr-defined]
    fake_bank.create_bank_engine = lambda url: _FakeEngine()  # type: ignore[attr-defined]
    fake_bank.create_session_factory = (  # type: ignore[attr-defined]
        lambda engine: lambda: _FakeSessionCtx()
    )
    fake_bank.ingest_policy_documents = _fake_ingest  # type: ignore[attr-defined]
    fake_bank.load_tau2_policy_documents = (  # type: ignore[attr-defined]
        mod.load_policy_documents
    )
    monkeypatch.setitem(sys.modules, "resolvedesk_bank", fake_bank)

    out_json = tmp_path / "results" / "hybrid.json"
    rc = mod.main(
        [
            "--mode",
            "hybrid_rrf",
            "--split-path",
            str(split_path),
            "--tasks-path",
            str(tasks_path),
            "--documents-dir",
            str(docs_dir),
            "--database-url",
            "postgresql+psycopg://localhost/testdb",
            "--chunk-strategy",
            "split",
            "--max-words",
            "120",
            "--overlap-words",
            "20",
            "--embedding-model",
            "custom/embed",
            "--reranker-model",
            "custom/rerank",
            "--rerank-top-n",
            "15",
            "--rrf-k",
            "40",
            "--candidate-limit",
            "50",
            "--delete-missing",
            "--verify-idempotency",
            "--batch-size",
            "16",
            "--cache-dir",
            str(tmp_path / "cache"),
            "--output-json",
            str(out_json),
        ]
    )
    assert rc == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["mode"] == "hybrid_rrf"
    assert payload["model_name"] == "custom/embed + custom/rerank"
    assert payload["chunk_strategy"] == "split"
    assert payload["recall_at_10"] == pytest.approx(1.0)
    assert payload["mrr"] == pytest.approx(1.0)
    assert payload["idempotency_check"] == {
        "passed": True,
        "second_pass_stats": {
            "inserted": 0,
            "updated": 0,
            "skipped": 4,
            "deleted": 0,
            "chunks_written": 0,
        },
    }
    assert events["disposed"] == 1
    assert events["embedders"] == [
        {"model_name": "custom/embed", "batch_size": 16, "cache_dir": str(tmp_path / "cache")}
    ]
    assert events["rerankers"] == [
        {"model_name": "custom/rerank", "cache_dir": str(tmp_path / "cache")}
    ]
    assert len(events["ingest_calls"]) == 2
    assert events["ingest_calls"][0]["chunk_strategy"] == "split"
    assert events["ingest_calls"][0]["max_words"] == 120
    assert events["ingest_calls"][0]["overlap_words"] == 20
    assert events["ingest_calls"][0]["delete_missing"] is True
    assert events["retriever_kwargs"][0]["rrf_k"] == 40
    assert events["retriever_kwargs"][0]["candidate_limit"] == 50
    assert events["retriever_kwargs"][0]["rerank_top_n"] == 15
    capsys.readouterr()

    # FTS mode must not instantiate embedder or reranker when omitted.
    rc_fts = mod.main(
        [
            "--mode",
            "fts",
            "--split-path",
            str(split_path),
            "--tasks-path",
            str(tasks_path),
            "--documents-dir",
            str(docs_dir),
            "--database-url",
            "postgresql+psycopg://localhost/testdb",
        ]
    )
    assert rc_fts == 0
    fts_payload = json.loads(capsys.readouterr().out)
    assert fts_payload["model_name"] == "postgres-fts"
    assert "idempotency_check" not in fts_payload
    assert len(events["embedders"]) == 1
    assert len(events["rerankers"]) == 1
    assert events["disposed"] == 2
    assert events["ingest_calls"][2]["embedder"] is None


def test_postgres_cli_scrubs_credentials_and_validates_numeric_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    mod = _load_eval_retrieval()
    split_path, tasks_path, docs_dir = _write_synthetic_fixture(tmp_path)

    class _FakeOperationalError(SQLAlchemyError):
        pass

    fake_bank = ModuleType("resolvedesk_bank")

    def _boom_sqlalchemy(url: str) -> None:
        raise _FakeOperationalError(f"failed connecting to {url}")

    fake_bank.FastEmbedTextEmbedder = object  # type: ignore[attr-defined]
    fake_bank.FastEmbedReranker = object  # type: ignore[attr-defined]
    fake_bank.PostgresPolicyRetriever = object  # type: ignore[attr-defined]
    fake_bank.create_bank_engine = _boom_sqlalchemy  # type: ignore[attr-defined]
    fake_bank.create_session_factory = lambda e: e  # type: ignore[attr-defined]
    fake_bank.ingest_policy_documents = lambda *a, **kw: None  # type: ignore[attr-defined]
    fake_bank.load_tau2_policy_documents = mod.load_policy_documents  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "resolvedesk_bank", fake_bank)

    # SQLAlchemyError with user:pass URL
    rc = mod.main(
        [
            "--mode",
            "fts",
            "--split-path",
            str(split_path),
            "--tasks-path",
            str(tasks_path),
            "--documents-dir",
            str(docs_dir),
            "--database-url",
            "postgresql+psycopg://alice:supersecretpass@localhost:5432/bank",
        ]
    )
    assert rc != 0
    captured = capsys.readouterr()
    assert "supersecretpass" not in captured.err
    assert "supersecretpass" not in captured.out
    assert "***:***" in captured.err

    # SQLAlchemyError with single-token URL and password= query param
    def _boom_token_and_query(url: str) -> None:
        raise _FakeOperationalError(
            "conn failed: postgresql://tokensecret@db:5432/bank?sslmode=require&password=qssecret"
        )

    fake_bank.create_bank_engine = _boom_token_and_query  # type: ignore[attr-defined]
    rc_tok = mod.main(
        [
            "--mode",
            "fts",
            "--split-path",
            str(split_path),
            "--tasks-path",
            str(tasks_path),
            "--documents-dir",
            str(docs_dir),
            "--database-url",
            "postgresql+psycopg://localhost:5432/bank",
        ]
    )
    assert rc_tok != 0
    captured_tok = capsys.readouterr()
    assert "tokensecret" not in captured_tok.err
    assert "tokensecret" not in captured_tok.out
    assert "qssecret" not in captured_tok.err
    assert "qssecret" not in captured_tok.out
    assert "://***@db:5432/bank?sslmode=require&password=***" in captured_tok.err

    # Non-URL text stays intact
    assert mod._scrub_url_credentials("invalid password=literal value") == (
        "invalid password=literal value"
    )
    assert mod._scrub_url_credentials("contact user@example.com") == (
        "contact user@example.com"
    )

    rc_bad = mod.main(
        [
            "--mode",
            "fts",
            "--split-path",
            str(split_path),
            "--max-words",
            "50",
            "--overlap-words",
            "50",
            "--dry-run",
        ]
    )
    assert rc_bad != 0
    assert "overlap_words" in capsys.readouterr().err
