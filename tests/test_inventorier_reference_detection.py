from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

RACINE = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def module() -> ModuleType:
    path = RACINE / "scripts" / "deploy" / "inventorier_reference_detection.py"
    spec = importlib.util.spec_from_file_location("inventorier_reference_detection", path)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def test_resumer_partition_ne_garde_que_les_parquet(module: ModuleType) -> None:
    entries = [
        SimpleNamespace(path="analytics/events/date=2026-11-20/a.parquet", size=10),
        SimpleNamespace(path="analytics/events/date=2026-11-20/b.parquet", size=20),
        SimpleNamespace(path="analytics/events/date=2026-11-20/notes.txt", size=5),
        SimpleNamespace(path="analytics/events/date=2026-11-20/../secret.parquet", size=5),
    ]

    result = module.resumer_partition(entries, "analytics/events/date=2026-11-20/")

    assert result["files"] == 2
    assert result["bytes"] == 30
    assert result["sample"] == [
        "analytics/events/date=2026-11-20/a.parquet",
        "analytics/events/date=2026-11-20/b.parquet",
    ]


def test_inventorier_marque_les_partitions_absentes(module: ModuleType) -> None:
    class ApiAbsente:
        def list_repo_tree(self, **kwargs: object) -> list[object]:
            raise type("EntryNotFoundError", (Exception,), {})()

    rapport = module.inventorier(ApiAbsente(), "owner/data", "2026-11-20", ["abc"], "token")

    assert rapport["revisions"][0]["analytics/events"] == {
        "files": 0,
        "bytes": 0,
        "absent": True,
    }


def test_revisions_dedoublonne_et_borne(module: ModuleType) -> None:
    commits = [SimpleNamespace(commit_id=f"c{index}") for index in range(5)]

    revisions = module._revisions_a_inspecter("head", ["c1"], commits, 3)

    assert revisions == ["head", "c1", "c0", "c2"]
