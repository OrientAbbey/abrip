from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

RACINE = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def scripts() -> dict[str, ModuleType]:
    loaded = {}
    for name in ("comparer_curation_reference", "telecharger_reference_curation"):
        path = RACINE / "scripts" / "deploy" / f"{name}.py"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        loaded[name] = module
    return loaded

JOUR = "2026-11-20"
COLLECTEUR = "rrc19"


def _partition(root: Path, table: str) -> Path:
    path = root / table / f"date={JOUR}" / f"collector={COLLECTEUR}"
    path.mkdir(parents=True)
    return path


def _manifest(path: Path, collector: str = COLLECTEUR) -> Path:
    manifest = path / "reference-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "date": JOUR,
                "collector": collector,
                "repo_id": "OrientAbbey/abrip-data",
                "revision": "a" * 40,
            }
        ),
        encoding="utf-8",
    )
    return manifest


def test_comparaison_reconnait_les_partitions_vides(tmp_path, scripts):
    baseline = tmp_path / "baseline" / "curated"
    candidate = tmp_path / "candidate" / "curated"
    baseline.mkdir(parents=True)
    candidate.mkdir(parents=True)
    report = scripts["comparer_curation_reference"].compare(
        baseline,
        candidate,
        day=JOUR,
        collector="route-views.jinx",
        manifest_path=_manifest(tmp_path, "route-views.jinx"),
        temp_directory=tmp_path / "duckdb-temp",
    )

    assert report["result"] == "identical"
    assert all(table["matches"] for table in report["tables"].values())


def test_comparaison_binaire_identique_est_exacte(tmp_path, scripts):
    baseline = tmp_path / "baseline" / "curated"
    candidate = tmp_path / "candidate" / "curated"
    source = _partition(baseline, "bgp_elements") / "part-00000.parquet"
    pq.write_table(pa.table({"asn": [1, 2], "prefix": ["1.1.1.0/24", None]}), source)
    target = _partition(candidate, "bgp_elements") / source.name
    shutil.copyfile(source, target)

    report = scripts["comparer_curation_reference"].compare(
        baseline,
        candidate,
        day=JOUR,
        collector=COLLECTEUR,
        manifest_path=_manifest(tmp_path),
        temp_directory=tmp_path / "duckdb-temp",
    )

    assert report["result"] == "identical"
    assert report["tables"]["bgp_elements"]["method"] == "sha256_identical"


def test_comparaison_semantique_garde_les_doublons_et_nulls(tmp_path, scripts):
    baseline = tmp_path / "baseline" / "curated"
    candidate = tmp_path / "candidate" / "curated"
    gauche = _partition(baseline, "bgp_elements") / "part-00000.parquet"
    droite = _partition(candidate, "bgp_elements") / "part-00000.parquet"
    pq.write_table(pa.table({"asn": [1, 1, 2, None], "prefix": ["a", "a", "b", None]}), gauche)
    pq.write_table(pa.table({"asn": [None, 2, 1, 1], "prefix": [None, "b", "a", "a"]}), droite)

    report = scripts["comparer_curation_reference"].compare(
        baseline,
        candidate,
        day=JOUR,
        collector=COLLECTEUR,
        manifest_path=_manifest(tmp_path),
        temp_directory=tmp_path / "duckdb-temp",
        bucket_target_rows=1,
    )

    assert report["result"] == "identical"
    assert report["tables"]["bgp_elements"]["method"] == "bucketed_except_all"
    assert report["tables"]["bgp_elements"]["baseline_only_rows"] == 0
    assert report["tables"]["bgp_elements"]["candidate_only_rows"] == 0
    assert report["tables"]["bgp_elements"]["bucket_count"] > 1


def test_comparaison_par_lots_garde_listes_nulls_et_doublons(tmp_path, scripts):
    baseline = tmp_path / "baseline" / "curated"
    candidate = tmp_path / "candidate" / "curated"
    gauche = _partition(baseline, "bgp_elements") / "part-00000.parquet"
    droite = _partition(candidate, "bgp_elements") / "part-00000.parquet"
    pq.write_table(
        pa.table(
            {
                "asn": pa.array([1, 1, None, 3], type=pa.int64()),
                "as_path": pa.array([[1, 2], [1, 2], None, []], type=pa.list_(pa.int64())),
                "prefix": ["a", "a", None, "d"],
            }
        ),
        gauche,
    )
    pq.write_table(
        pa.table(
            {
                "asn": pa.array([None, 3, 1, 1], type=pa.int64()),
                "as_path": pa.array([None, [], [1, 2], [1, 2]], type=pa.list_(pa.int64())),
                "prefix": [None, "d", "a", "a"],
            }
        ),
        droite,
    )

    report = scripts["comparer_curation_reference"].compare(
        baseline,
        candidate,
        day=JOUR,
        collector=COLLECTEUR,
        manifest_path=_manifest(tmp_path),
        temp_directory=tmp_path / "duckdb-temp",
        bucket_target_rows=1,
    )

    assert report["result"] == "identical"
    assert report["tables"]["bgp_elements"]["bucket_count"] == 4
    assert report["tables"]["bgp_elements"]["baseline_only_rows"] == 0


def test_comparaison_streaming_traite_plusieurs_batches_arrow(tmp_path, scripts):
    baseline = tmp_path / "baseline" / "curated"
    candidate = tmp_path / "candidate" / "curated"
    gauche = _partition(baseline, "bgp_elements") / "part-00000.parquet"
    droite = _partition(candidate, "bgp_elements") / "part-00000.parquet"
    row_count = 70_000
    rows = pa.table(
        {
            "asn": [index % 1300 for index in range(row_count)],
            "prefix": [
                None if index % 19 == 0 else f"prefix-{index % 37}"
                for index in range(row_count)
            ],
        }
    )
    pq.write_table(rows, gauche)
    pq.write_table(rows.take(pa.array(range(row_count - 1, -1, -1))), droite)

    report = scripts["comparer_curation_reference"].compare(
        baseline,
        candidate,
        day=JOUR,
        collector=COLLECTEUR,
        manifest_path=_manifest(tmp_path),
        temp_directory=tmp_path / "duckdb-temp",
        bucket_target_rows=1000,
    )

    assert report["result"] == "identical"
    assert report["tables"]["bgp_elements"]["bucket_count"] == 70
    assert report["tables"]["bgp_elements"]["largest_bucket_rows"] < row_count


def test_comparaison_par_lots_detecte_un_doublon_reparti_en_plusieurs_fichiers(
    tmp_path, scripts
):
    baseline = tmp_path / "baseline" / "curated"
    candidate = tmp_path / "candidate" / "curated"
    left = _partition(baseline, "bgp_elements")
    right = _partition(candidate, "bgp_elements")
    pq.write_table(pa.table({"asn": [1, 1, 2]}), left / "part-00000.parquet")
    pq.write_table(pa.table({"asn": [1]}), left / "part-00001.parquet")
    pq.write_table(pa.table({"asn": [1, 2]}), right / "part-00000.parquet")

    report = scripts["comparer_curation_reference"].compare(
        baseline,
        candidate,
        day=JOUR,
        collector=COLLECTEUR,
        manifest_path=_manifest(tmp_path),
        temp_directory=tmp_path / "duckdb-temp",
        bucket_target_rows=1,
    )

    assert report["result"] == "different"
    assert report["tables"]["bgp_elements"]["baseline_only_rows"] == 2
    assert report["tables"]["bgp_elements"]["candidate_only_rows"] == 0
    assert list((tmp_path / "duckdb-temp").iterdir()) == []


def test_comparaison_detecte_une_ligne_dupliquee_manquante(tmp_path, scripts):
    baseline = tmp_path / "baseline" / "curated"
    candidate = tmp_path / "candidate" / "curated"
    gauche = _partition(baseline, "bgp_elements") / "part-00000.parquet"
    droite = _partition(candidate, "bgp_elements") / "part-00000.parquet"
    pq.write_table(pa.table({"asn": [1, 1, 2]}), gauche)
    pq.write_table(pa.table({"asn": [1, 2]}), droite)

    report = scripts["comparer_curation_reference"].compare(
        baseline,
        candidate,
        day=JOUR,
        collector=COLLECTEUR,
        manifest_path=_manifest(tmp_path),
        temp_directory=tmp_path / "duckdb-temp",
    )

    assert report["result"] == "different"
    assert report["tables"]["bgp_elements"]["baseline_only_rows"] == 1
    assert report["tables"]["bgp_elements"]["candidate_only_rows"] == 0


def test_comparaison_refuse_un_manifeste_d_une_autre_partition(tmp_path, scripts):
    baseline = tmp_path / "baseline" / "curated"
    candidate = tmp_path / "candidate" / "curated"
    baseline.mkdir(parents=True)
    candidate.mkdir(parents=True)
    manifest = _manifest(tmp_path)
    manifest.write_text(
        json.dumps({"date": "2026-11-21", "collector": COLLECTEUR}), encoding="utf-8"
    )

    with pytest.raises(ValueError, match="manifeste"):
        scripts["comparer_curation_reference"].compare(
            baseline,
            candidate,
            day=JOUR,
            collector=COLLECTEUR,
            manifest_path=manifest,
            temp_directory=tmp_path / "duckdb-temp",
        )


def test_liste_parquet_hf_rejette_les_chemins_non_surs(scripts):
    class Entree:
        def __init__(self, path: str, size: int = 1):
            self.path = path
            self.size = size

    prefix = "curated/bgp_elements/date=2026-11-20/collector=rrc19/"
    files = scripts["telecharger_reference_curation"]._safe_parquet_files(
        [
            Entree(prefix + "part.parquet", 42),
            Entree(prefix + "../outside.parquet"),
            Entree(prefix + ".cache/secret.parquet"),
            Entree("curated/other/date=2026-11-20/collector=rrc19/part.parquet"),
        ],
        prefix,
    )

    assert files == [{"path": prefix + "part.parquet", "size_bytes": 42}]


def _mock_huggingface(monkeypatch, size: int = 3, missing_rib: bool = False):
    hub = ModuleType("huggingface_hub")
    errors = ModuleType("huggingface_hub.errors")

    class EntryNotFoundError(Exception):
        pass

    class RemoteEntryNotFoundError(EntryNotFoundError):
        pass

    class Api:
        def __init__(self, token: str):
            assert token == "test-token"

        def repo_info(self, **_kwargs):
            return SimpleNamespace(sha="b" * 40)

        def list_repo_tree(self, *, path_in_repo: str, **_kwargs):
            if "/rib_snapshots/" in path_in_repo and missing_rib:
                def missing_entry():
                    raise RemoteEntryNotFoundError(path_in_repo)
                    yield

                return missing_entry()
            if "/rib_snapshots/" in path_in_repo:
                return []
            return [SimpleNamespace(path=path_in_repo + "/part-00000.parquet", size=size)]

    telecharges = []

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


def test_telechargement_reference_epingle_revision_et_accepte_partition_vide(
    tmp_path, scripts, monkeypatch
):
    telecharges = _mock_huggingface(monkeypatch, missing_rib=True)

    manifest = scripts["telecharger_reference_curation"].download_reference(
        "owner/dataset", JOUR, COLLECTEUR, tmp_path / "reference", "test-token"
    )

    assert manifest["revision"] == "b" * 40
    assert manifest["total_bytes"] == 3
    assert len(telecharges) == 1
    assert (tmp_path / "reference" / "reference-manifest.json").is_file()


def test_telechargement_reference_refuse_taille_avant_telechargement(
    tmp_path, scripts, monkeypatch
):
    telecharges = _mock_huggingface(monkeypatch, size=5 * 1024**3 + 1)

    with pytest.raises(ValueError, match="trop volumineuse"):
        scripts["telecharger_reference_curation"].download_reference(
            "owner/dataset", JOUR, COLLECTEUR, tmp_path / "reference", "test-token"
        )

    assert not telecharges
