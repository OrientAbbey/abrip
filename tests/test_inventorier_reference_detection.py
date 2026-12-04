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
        SimpleNamespace(path="analytics/events/part-00000.parquet", size=10),
        SimpleNamespace(path="analytics/events/part-00001.parquet", size=20),
        SimpleNamespace(path="analytics/events/notes.txt", size=5),
        SimpleNamespace(path="analytics/events/../secret.parquet", size=5),
        SimpleNamespace(path="analytics/events/.cache/blob.parquet", size=5),
    ]

    result = module.resumer_partition(entries, "analytics/events/")

    assert result["files"] == 2
    assert result["bytes"] == 30
    assert result["sample"] == [
        "analytics/events/part-00000.parquet",
        "analytics/events/part-00001.parquet",
    ]


@pytest.mark.parametrize("error_name", ["EntryNotFoundError", "RemoteEntryNotFoundError"])
def test_inventorier_marque_les_repertoires_absents(module: ModuleType, error_name: str) -> None:
    class ApiAbsente:
        def list_repo_tree(self, **kwargs: object) -> list[object]:
            raise type(error_name, (Exception,), {})()

    rapport = module.inventorier(ApiAbsente(), "owner/data", "2026-11-20", ["abc"], "token")

    assert rapport["revisions"][0]["analytics/events"] == {
        "files": 0,
        "bytes": 0,
        "absent": True,
    }


def test_inventorier_liste_les_repertoires_a_plat(module: ModuleType) -> None:
    appels: list[str] = []

    class Api:
        def list_repo_tree(self, **kwargs: object) -> list[object]:
            appels.append(str(kwargs["path_in_repo"]))
            return []

    module.inventorier(Api(), "owner/data", "2026-11-20", ["abc"], "token")

    assert appels == ["analytics/events", "analytics/incidents"]


def test_revisions_dedoublonne_et_borne(module: ModuleType) -> None:
    commits = [SimpleNamespace(commit_id=f"c{index}") for index in range(5)]

    revisions = module._revisions_a_inspecter("head", ["c1"], commits, 3)

    assert revisions == ["head", "c1", "c0", "c2"]
