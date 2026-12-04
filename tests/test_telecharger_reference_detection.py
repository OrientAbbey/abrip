from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

RACINE = Path(__file__).resolve().parents[1]

JOUR = "2026-11-20"
REVISION = "b" * 40


@pytest.fixture(scope="module")
def module() -> ModuleType:
    path = RACINE / "scripts" / "deploy" / "telecharger_reference_detection.py"
    spec = importlib.util.spec_from_file_location("telecharger_reference_detection", path)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def _mock_huggingface(
    monkeypatch: pytest.MonkeyPatch, *, size: int = 3, missing_incidents: bool = False
):
    hub = ModuleType("huggingface_hub")
    errors = ModuleType("huggingface_hub.errors")

    class EntryNotFoundError(Exception):
        pass

    class RemoteEntryNotFoundError(EntryNotFoundError):
        pass

    class Api:
        def __init__(self, token: str):
            assert token == "test-token"

        def list_repo_tree(self, *, path_in_repo: str, **_kwargs):
            if path_in_repo == "analytics/incidents" and missing_incidents:

                def missing_entry():
                    raise RemoteEntryNotFoundError(path_in_repo)
                    yield

                return missing_entry()
            return [
                SimpleNamespace(path=f"{path_in_repo}/part-00000.parquet", size=size),
                SimpleNamespace(path=f"{path_in_repo}/notes.txt", size=size),
            ]

    telecharges: list[str] = []

    def download(*, filename: str, local_dir: str, **_kwargs):
        path = Path(local_dir) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        telecharges.append(filename)
        return str(path)

    errors.EntryNotFoundError = EntryNotFoundError
    errors.RemoteEntryNotFoundError = RemoteEntryNotFoundError
    hub.errors = errors
    hub.HfApi = Api
    hub.hf_hub_download = download
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setitem(sys.modules, "huggingface_hub.errors", errors)
    return telecharges


def test_liste_parquet_rejette_les_chemins_non_surs(module: ModuleType) -> None:
    prefix = "analytics/events/"
    files = module._safe_parquet_files(
        [
            SimpleNamespace(path=prefix + "part.parquet", size=42),
            SimpleNamespace(path=prefix + "../outside.parquet"),
            SimpleNamespace(path=prefix + ".cache/secret.parquet"),
            SimpleNamespace(path="analytics/other/part.parquet"),
            SimpleNamespace(path=prefix + "notes.txt"),
        ],
        prefix,
    )

    assert files == [{"path": prefix + "part.parquet", "size_bytes": 42}]


def test_telechargement_ecrit_un_manifeste_avec_empreintes(tmp_path, module, monkeypatch):
    telecharges = _mock_huggingface(monkeypatch)

    manifest = module.download_reference(
        "owner/dataset", REVISION, tmp_path / "reference", "test-token", day=JOUR
    )

    assert manifest["revision"] == REVISION
    assert manifest["tables"] == {"analytics/events": 1, "analytics/incidents": 1}
    assert manifest["total_bytes"] == 6
    assert len(telecharges) == 2
    assert all(item["sha256"] for item in manifest["files"])
    stored = json.loads((tmp_path / "reference" / "reference-manifest.json").read_text())
    assert stored["files"] == manifest["files"]


def test_table_absente_est_acceptee(tmp_path, module, monkeypatch):
    _mock_huggingface(monkeypatch, missing_incidents=True)

    manifest = module.download_reference(
        "owner/dataset", REVISION, tmp_path / "reference", "test-token", day=JOUR
    )

    assert manifest["tables"] == {"analytics/events": 1, "analytics/incidents": 0}
    assert manifest["total_bytes"] == 3


def test_refuse_une_reference_trop_volumineuse_avant_telechargement(tmp_path, module, monkeypatch):
    telecharges = _mock_huggingface(monkeypatch, size=5 * 1024**3 + 1)

    with pytest.raises(ValueError, match="trop volumineuse"):
        module.download_reference(
            "owner/dataset", REVISION, tmp_path / "reference", "test-token", day=JOUR
        )

    assert telecharges == []


def test_valide_la_revision(module: ModuleType) -> None:
    with pytest.raises(ValueError, match="revision"):
        module.download_reference("owner/dataset", "../bad", Path("x"), "token", day=JOUR)
