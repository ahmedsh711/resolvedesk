import json
import random
from pathlib import Path

SPLIT_PATH = Path(__file__).resolve().parents[1] / "evals" / "splits" / "banking_knowledge_v1.json"
EXPECTED_TAU2_COMMIT = "989d3285ae669e49503324bdb9981bf14fccedeb"


def test_eval_split_metadata_and_invariants() -> None:
    raw_text = SPLIT_PATH.read_text(encoding="utf-8")
    assert raw_text.endswith("\n")

    data = json.loads(raw_text)
    assert data["domain"] == "banking_knowledge"
    assert data["tau2_commit"] == EXPECTED_TAU2_COMMIT
    assert data["seed"] == 42

    dev = data["dev"]
    val = data["val"]
    test = data["test"]

    assert len(dev) == 30
    assert len(val) == 20
    assert len(test) == 47
    assert data["counts"] == {"dev": 30, "val": 20, "test": 47, "total": 97}

    all_ids = [*dev, *val, *test]
    assert all(isinstance(task_id, str) and task_id != "" for task_id in all_ids)
    assert len(set(all_ids)) == 97

    dev_set, val_set, test_set = set(dev), set(val), set(test)
    assert dev_set.isdisjoint(val_set)
    assert dev_set.isdisjoint(test_set)
    assert val_set.isdisjoint(test_set)


def test_eval_split_is_deterministic_from_seed() -> None:
    data = json.loads(SPLIT_PATH.read_text(encoding="utf-8"))
    dev = data["dev"]
    val = data["val"]
    test = data["test"]

    ordered = sorted([*dev, *val, *test])
    random.Random(42).shuffle(ordered)  # noqa: S311

    assert dev == ordered[:30]
    assert val == ordered[30:50]
    assert test == ordered[50:97]
